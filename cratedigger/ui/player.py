"""Listening: one player for the whole app, the bar at the bottom of the window, and the play buttons in the lists.

A song with a file plays in full. One without plays the 30-second official preview (core/previews.py), and says so.
"""
from __future__ import annotations

import hashlib
import logging
import tempfile
import threading
from pathlib import Path
from typing import Callable

import numpy as np
from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QSizePolicy, QSlider, QStyle, QStyledItemDelegate,
                               QTableView, QVBoxLayout, QWidget)

from ..core import playback, previews
from ..core.library import display_artist
from . import theme
from .common import ElidedLabel, SortProxy, fmt_dur, run_bg, selected_rows, visible_rows
from .icons import icon, pixmap

log = logging.getLogger(__name__)
FILE, PREVIEW = "file", "preview"


def song(track_id: int | None, artists: str, title: str, path: str | None = None, isrc: str = "") -> dict:
    """What the player needs to know. path: this very file, instead of the best one the track has.
    A song that is in no playlist has no track_id; a preview is then looked up by its name."""
    return {"key": track_id or f"{artists}|{title}", "track_id": track_id, "artists": artists or "", "isrc": isrc,
            "artist": display_artist(artists or ""), "title": title or "", "path": path}


def same(a: dict | None, b: dict | None) -> bool:
    return bool(a and b) and a["key"] == b["key"] and (a["path"] == b["path"] or not (a["path"] and b["path"]))


class Player(QObject):
    changed = Signal()                  # another song, state or message
    moved = Signal()                    # the position
    wave = Signal(object)               # numpy array, or None

    def __init__(self, svc, parent=None):
        super().__init__(parent)
        self.svc = svc
        self.engine = playback.Engine()
        self.engine.volume = svc.settings.volume
        self._ready = False
        self._preparing = threading.Lock()
        self._ask = 0                   # the latest request; answers to older ones are dropped
        self.song: dict | None = None
        self.source = ""                # FILE | PREVIEW
        self.service = ""               # where the preview came from
        self.loading = False
        self.message = ""
        self.problem = False
        self._queue: list[dict] = []    # the list it was started from, for previous and next
        self._queue_start = 0.0
        self._tmp = tempfile.TemporaryDirectory(prefix="cratedigger-previews-")
        self._clips: dict = {}                       # song key -> (file, service), for this session only
        self._file_at: dict[str, float] = {}            # where a file was left to compare it with the preview
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(100)
        playback.remove_leftovers()

    # ------------------------------------------------------------ state
    @property
    def playing(self) -> bool:
        return self.engine.playing or self.loading

    def is_playing(self, s: dict) -> bool:
        return self.playing and same(s, self.song)

    def file_for(self, s: dict) -> str | None:
        if s["path"]:
            return s["path"] if self.svc.playable(s["path"]) else None
        return self.svc.file_to_play(s["track_id"]) if s["track_id"] else None

    def can_compare(self) -> bool:
        return bool(self.song and self.source and self.file_for(self.song))

    # ------------------------------------------------------------ control
    def toggle(self, s: dict, queue: list[dict] | None = None, source: str = "", start: float = 0.0) -> None:
        """The play button of a song: play it, or pause and go on if it is this one already."""
        if same(s, self.song) and not self.problem and (not source or source == self.source):
            self.play_pause()
        else:
            self.play(s, queue, source, start)

    def play_pause(self) -> None:
        if self.loading:
            self.stop()
        elif self.engine.playing:
            self.engine.pause()
        elif self.song:
            self.message = ""
            if self.problem or not self.source:
                self.play(self.song, None, self.source)
                return
            self._try(self.engine.resume)
        self.changed.emit()

    def play(self, s: dict, queue: list[dict] | None = None, source: str = "", start: float = 0.0) -> None:
        """source: FILE or PREVIEW; by default the file if there is one."""
        self._ask += 1
        ask = self._ask
        self.engine.stop()
        self.song, self.source, self.service, self.message, self.problem = s, "", "", "", False
        if queue is not None:
            self._queue, self._queue_start = queue, start
        self.wave.emit(None)
        self.loading = True
        if not self._ready:
            self.message = "Setting up the player, one time only…"
            self.changed.emit()
            run_bg(self._prepare, on_done=lambda _: ask == self._ask and self._find(ask, source, start),
                   on_fail=lambda msg: self._fail(ask, msg))
            return
        self._find(ask, source, start)

    def _prepare(self) -> None:
        with self._preparing:           # several songs can be pressed while it runs
            if self._ready:
                return
            try:
                self.engine.prepare()
            except Exception as e:
                log.warning("sounddevice cannot be used (%s); playing with afplay", e)
                other = playback.AfplayEngine()
                other.volume = self.engine.volume
                other.prepare()
                self.engine = other
            self._ready = True

    def _find(self, ask: int, source: str, start: float) -> None:
        s = self.song
        self.message = ""
        path = self.file_for(s) if source != PREVIEW else None
        if path:
            self._start(ask, path, FILE, start)
            return
        if source == FILE or (s["path"] and source != PREVIEW and Path(s["path"]).exists()):
            self._fail(ask, "This file cannot be played: it is missing, or the virus scan stopped it.")
            return
        if s["key"] in self._clips:
            clip, self.service = self._clips[s["key"]]
            self._start(ask, clip, PREVIEW, 0)
            return
        if not self.svc.settings.online_previews:
            self._fail(ask, "Online previews are switched off in Settings.")
            return
        self.message = "Looking for a preview…"
        self.changed.emit()
        run_bg(self._fetch, s, on_done=lambda got: self._fetched(ask, s, got),
               on_fail=lambda msg: self._fail(ask, msg))

    def _fetch(self, s: dict):
        t = self.svc.db.one("SELECT * FROM tracks WHERE id=?", (s["track_id"],)) if s["track_id"] else None
        p = previews.find(t or {**s, "duration_ms": None})
        name = hashlib.sha1(str(s["key"]).encode()).hexdigest()
        return (str(previews.download(p, Path(self._tmp.name), name)), p.service) if p else None

    def _fetched(self, ask: int, s: dict, got) -> None:
        if got:
            self._clips[s["key"]] = got
        if ask != self._ask:
            return
        if not got:
            self._fail(ask, "No official preview exists for this version.")
            return
        self.service = got[1]
        self._start(ask, got[0], PREVIEW, 0)

    def _start(self, ask: int, path: str, source: str, start: float) -> None:
        if ask != self._ask:
            return
        self.loading, self.source, self.message = False, source, ""
        if start < 0:                   # a share of the length, for jumping past the intro
            try:
                start = playback.duration_of(path) * -start
            except playback.PlaybackError:
                start = 0
        if self._try(lambda: self.engine.play(path, start)):
            run_bg(playback.waveform, path, source == FILE,
                   on_done=lambda w: ask == self._ask and self.wave.emit(w),
                   on_fail=lambda msg: log.info("no waveform of %s: %s", path, msg))
        self.changed.emit()

    def _try(self, fn) -> bool:
        try:
            fn()
            return True
        except Exception as e:
            log.warning("cannot play: %s", e)
            self.engine.stop()
            self.message, self.problem = str(e), True
            return False

    def _fail(self, ask: int, msg: str) -> None:
        if ask == self._ask:
            self.loading, self.message, self.problem = False, msg, True
            self.changed.emit()

    def stop(self) -> None:
        self._ask += 1
        self.engine.stop()
        self.song, self.source, self.loading, self.message, self.problem = None, "", False, "", False
        self.wave.emit(None)
        self.changed.emit()

    def seek(self, seconds: float) -> None:
        if self.source and not self.problem and self._try(lambda: self.engine.seek(seconds)):
            self.moved.emit()

    def skip(self, seconds: float) -> None:
        if self.engine.playing:
            self.seek(self.engine.position + seconds)

    def compare(self) -> None:
        """Change between the file and the official preview of the same song."""
        if self.source == FILE:
            self._file_at[self.file_for(self.song) or ""] = self.engine.position
            self.play(self.song, None, PREVIEW)
        elif self.song:
            self.play(self.song, None, FILE, self._file_at.get(self.file_for(self.song) or "", 0.0))

    def neighbour(self, by: int) -> dict | None:
        i = next((i for i, s in enumerate(self._queue) if same(s, self.song)), None)
        return self._queue[i + by] if i is not None and 0 <= i + by < len(self._queue) else None

    def step(self, by: int) -> None:
        if s := self.neighbour(by):
            self.play(s, start=self._queue_start)

    def set_volume(self, v: float) -> None:
        self.engine.volume = self.svc.settings.volume = v

    def _tick(self) -> None:
        was = self.engine.playing
        if not was:
            return
        try:
            self.engine.tick()
        except playback.PlaybackError as e:     # paused; Play tries again
            self.message = str(e)
            self.changed.emit()
        self.moved.emit()
        if not self.engine.playing:
            self.changed.emit()

    def close(self) -> None:
        self._timer.stop()
        self._ask += 1
        self.engine.stop()
        self._tmp.cleanup()


# ------------------------------------------------------------------ the bar
class WaveView(QWidget):
    """The song as bars: how loud it is, with the bass inside. Click or drag to jump."""
    clicked = Signal(float)             # share of the length

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(160, 40)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAccessibleName("Position in the song")
        self._data = None
        self.at = 0.0
        self.active = False

    def set_data(self, data) -> None:
        self._data = data
        self.update()

    def set_state(self, active: bool, at: float) -> None:
        self.active, self.at = active, at
        self.setCursor(Qt.PointingHandCursor if active else Qt.ArrowCursor)
        self.update()

    def mousePressEvent(self, e):
        if self.active:
            self.clicked.emit(min(max(e.position().x() / self.width(), 0.0), 1.0))

    mouseMoveEvent = mousePressEvent

    def paintEvent(self, _):
        p = QPainter(self)
        p.setPen(Qt.NoPen)
        w, h = self.width(), self.height()
        n = max(1, w // 3)
        played = self.at * w if self.active else -1
        if self._data is None:
            p.setBrush(QColor(theme.BG4))
            p.drawRoundedRect(QRectF(0, h / 2 - 1.5, w, 3), 1.5, 1.5)
            if played > 0:
                p.setBrush(QColor(theme.ACCENT))
                p.drawRoundedRect(QRectF(0, h / 2 - 1.5, played, 3), 1.5, 1.5)
            return
        idx = np.linspace(0, self._data.shape[1], n + 1).astype(int)
        for i in range(n):
            a, b = idx[i], max(idx[i] + 1, idx[i + 1])
            x, on = i * 3, i * 3 < played
            for row, color in ((0, theme.ACCENT_DIM if on else theme.BG4), (1, theme.ACCENT if on else theme.FAINT)):
                v = max(2.0, float(self._data[row, a:b].max()) * h)
                p.setBrush(QColor(color))
                p.drawRoundedRect(QRectF(x, (h - v) / 2, 2, v), 1, 1)
        if played >= 0:
            p.fillRect(QRectF(played, 0, 1.5, h), QColor(theme.TEXT))


class PlayerBar(QWidget):
    def __init__(self, player: Player, parent=None):
        super().__init__(parent)
        self.player = player
        self.setObjectName("player")
        self.setAttribute(Qt.WA_StyledBackground)
        self.setFixedHeight(76)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(18, 8, 18, 8)
        lay.setSpacing(12)

        def button(name, tip, fn, size=18):
            b = QPushButton()
            b.setObjectName("ghost")
            b.setIcon(icon(name, theme.TEXT, size))
            b.setIconSize(QSize(size, size))
            b.setToolTip(tip)
            b.setAccessibleName(tip)
            b.clicked.connect(lambda: fn())
            b.setFocusPolicy(Qt.TabFocus)
            return b
        self.b_prev = button("previous", "Previous song in the list", lambda: player.step(-1))
        self.b_play = button("play", "Play or pause (Space)", player.play_pause, 20)
        self.b_play.setObjectName("round")
        self.b_play.setFixedSize(36, 36)
        self.b_next = button("next", "Next song in the list", lambda: player.step(1))
        about = QWidget()
        about.setObjectName("row")
        about.setFixedWidth(250)
        al = QVBoxLayout(about)
        al.setContentsMargins(0, 0, 0, 0)
        al.setSpacing(1)
        self.title, self.artist = ElidedLabel(), ElidedLabel()
        self.title.setStyleSheet("font-weight: 600;")
        self.artist.setObjectName("muted")
        self.kind = ElidedLabel()
        self.kind.setObjectName("small")
        for w in (self.title, self.artist, self.kind):
            al.addWidget(w)
        self.time, self.length = QLabel(), QLabel()
        for w in (self.time, self.length):
            w.setObjectName("small")
            w.setFixedWidth(38)
        self.time.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.view = WaveView()
        self.view.clicked.connect(lambda share: player.seek(share * player.engine.duration))
        self.b_other = QPushButton()
        self.b_other.setFocusPolicy(Qt.TabFocus)
        self.b_other.clicked.connect(self._other)
        loud = QLabel()
        loud.setPixmap(pixmap("volume"))
        self.volume = QSlider(Qt.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setValue(round(player.engine.volume * 100))
        self.volume.setFixedWidth(80)
        self.volume.setFocusPolicy(Qt.NoFocus)
        self.volume.setAccessibleName("Volume")
        self.volume.valueChanged.connect(lambda v: player.set_volume(v / 100))
        for w in (self.b_prev, self.b_play, self.b_next, about, self.time, self.view, self.length, self.b_other, loud, self.volume):
            lay.addWidget(w, 1 if w is self.view else 0)
        player.changed.connect(self.refresh)
        player.moved.connect(self._move)
        player.wave.connect(self.view.set_data)
        self.refresh()

    def refresh(self) -> None:
        p = self.player
        s = p.song
        self.title.setText(s["title"] if s else "Nothing playing")
        self.artist.setText(s["artist"] if s else "Press play next to any song")
        color = theme.MUTED
        if p.message:
            text, color = p.message, theme.WARN if p.problem else theme.MUTED
        elif p.source == PREVIEW:
            text, color = f"30-second preview from {p.service}, not your file", theme.INFO
        elif p.source == FILE:
            text = "Your file, " + Path(p.engine.path).suffix.lstrip(".").upper()
        else:
            text = ""
        self.kind.setText(text)
        self.kind.setToolTip(text)
        self.kind.setStyleSheet(f"color: {color};")
        self.b_play.setIcon(icon("wait" if p.loading else "pause" if p.engine.playing else "play", theme.BG, 18))
        self.b_play.setEnabled(s is not None)
        self.b_prev.setEnabled(p.neighbour(-1) is not None)
        self.b_next.setEnabled(p.neighbour(1) is not None)
        self._elsewhere = p.problem and s is not None and p.source != FILE
        self.b_other.setVisible(self._elsewhere or p.can_compare())
        self.b_other.setText("Look it up online" if self._elsewhere else
                             "Hear the official version" if p.source == FILE else "Back to my file")
        self.b_other.setToolTip("Open this song in Spotify, or search YouTube for it" if self._elsewhere else
                                "Compare your file with the official 30-second preview. They start at different places in "
                                "the song")
        self._move()

    def _move(self) -> None:
        p, e = self.player, self.player.engine
        on = bool(p.source) and not p.problem and e.duration > 0
        self.time.setText(fmt_dur(e.position) or "0:00" if on else "")
        self.length.setText(fmt_dur(e.duration) if on else "")
        self.view.set_state(on, e.position / e.duration if on else 0)

    def _other(self) -> None:
        if not self._elsewhere:
            self.player.compare()
            return
        open_elsewhere(self.player.svc, self.player.song)


def open_elsewhere(svc, s: dict) -> None:
    """The song on Spotify, or a YouTube search for it, in the browser."""
    from urllib.parse import quote_plus

    from ..core.review import spotify_url
    url = s["track_id"] and spotify_url(svc.db.scalar("SELECT spotify_uri FROM tracks WHERE id=?", (s["track_id"],)))
    QDesktopServices.openUrl(QUrl(url or "https://www.youtube.com/results?search_query="
                                  + quote_plus(f"{s['artist']} {s['title']}")))


# ------------------------------------------------------------------ play buttons in the lists
class PlayDelegate(QStyledItemDelegate):
    def __init__(self, view: QTableView, player: Player, to_song: Callable[[dict], dict]):
        super().__init__(view)
        self.player, self.to_song = player, to_song

    def paint(self, p, option, index):
        super().paint(p, option, index)
        proxy = index.model()
        s = self.to_song(proxy.sourceModel().rows[proxy.mapToSource(index).row()])
        current = same(s, self.player.song) and not self.player.problem
        name = "play" if not current else "wait" if self.player.loading else "pause" if self.player.playing else "play"
        over = option.state & QStyle.State_MouseOver
        pm = pixmap(name, theme.ACCENT if current else theme.TEXT if over else theme.MUTED, 16)
        c = option.rect.center()
        p.drawPixmap(c.x() - 8, c.y() - 8, pm)


class _Hover(QObject):
    def eventFilter(self, view, e):
        if e.type() == QEvent.MouseMove:
            idx = view.parent().indexAt(e.position().toPoint())
            view.setCursor(Qt.PointingHandCursor if idx.isValid() and idx.column() == 0 else Qt.ArrowCursor)
        return False


def add_play_buttons(view: QTableView, proxy: SortProxy, player: Player, to_song: Callable[[dict], dict],
                     start: float = 0.0, space: bool = True) -> None:
    """Make the first column of a list its play buttons; Space plays the selected song.
    start: where in the song, in seconds; below 0 it is a share of the length."""
    view.setItemDelegateForColumn(0, PlayDelegate(view, player, to_song))
    view.setMouseTracking(True)
    hover = _Hover(view)
    view.viewport().installEventFilter(hover)

    def toggle(row: dict):
        player.toggle(to_song(row), [to_song(r) for r in visible_rows(proxy)], start=start)

    def click(idx):
        if idx.column() == 0:
            toggle(proxy.sourceModel().rows[proxy.mapToSource(idx).row()])

    def selected():
        rows = selected_rows(view, proxy)
        if rows:
            toggle(rows[0])
        else:
            player.play_pause()
    view.clicked.connect(click)
    if space:
        QShortcut(QKeySequence("Space"), view, activated=selected, context=Qt.WidgetShortcut)
    player.changed.connect(view.viewport().update)
