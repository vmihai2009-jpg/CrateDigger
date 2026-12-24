"""The left side of the window: the pages, the playlists, and at the bottom what goes on behind the scenes."""
from __future__ import annotations

from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QLabel, QListWidget, QListWidgetItem, QMenu, QProgressBar, QPushButton, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget)

from . import theme
from .common import hbox
from .icons import icon

NAV = ["downloads", "review", "library"]
LABELS = {"downloads": "Downloads", "review": "Review", "library": "Library", "settings": "Settings"}
ID, COUNT = Qt.UserRole, Qt.UserRole + 1


class _Names(QStyledItemDelegate):
    """A playlist's name, and at the right how much of it is in the library."""

    def paint(self, p, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text, opt.text = opt.text, ""
        opt.widget.style().drawControl(QStyle.CE_ItemViewItem, opt, p, opt.widget)
        on = opt.state & QStyle.State_Selected
        box = option.rect.adjusted(18, 0, -18, 0)
        count = index.data(COUNT) or ""
        p.save()
        p.setFont(opt.font)
        fm = p.fontMetrics()
        w = fm.horizontalAdvance(count)
        p.setPen(QColor(theme.MUTED))
        p.drawText(box, Qt.AlignRight | Qt.AlignVCenter, count)
        box = QRect(box.left(), box.top(), box.width() - w - 8, box.height())
        p.setPen(QColor(theme.TEXT if on or option.state & QStyle.State_MouseOver else theme.MUTED))
        p.drawText(box, Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(text, Qt.ElideRight, box.width()))
        p.restore()


class Sidebar(QWidget):
    page = Signal(str)
    playlist = Signal(object)           # id, or None for all songs
    rename, delete, send = Signal(int), Signal(int), Signal(int)

    def __init__(self, svc, add_menu: QMenu, parent=None):
        super().__init__(parent)
        self.svc = svc
        self.setObjectName("side")
        self.setAttribute(Qt.WA_StyledBackground)
        self.setFixedWidth(228)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 10)
        lay.setSpacing(0)
        brand = QLabel(f"Crate<span style='color:{theme.ACCENT}'>Digger</span>")
        brand.setStyleSheet("font-weight: 700; font-size: 17px; padding: 20px 18px 14px 18px;")
        lay.addWidget(brand)
        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setIconSize(QSize(18, 18))
        for key in NAV:
            self.nav.addItem(QListWidgetItem(icon(key), LABELS[key]))
        self.nav.setFixedHeight(len(NAV) * 34 + 2)
        self.nav.itemClicked.connect(lambda i: self.page.emit(NAV[self.nav.row(i)]))
        self.nav.itemActivated.connect(lambda i: self.page.emit(NAV[self.nav.row(i)]))
        self.nav.setAccessibleName("Pages")
        lay.addWidget(self.nav)
        head = QLabel("Playlists")
        head.setObjectName("section")
        self.add = QPushButton("Add playlist")
        self.add.setObjectName("ghost")
        self.add.setIcon(icon("plus", theme.TEXT, 14))
        self.add.setStyleSheet(f"color: {theme.TEXT};")
        self.add.setToolTip("From Spotify or from a DJ set. You can also drop CSV files anywhere on this window")
        self.add.setMenu(add_menu)
        lay.addWidget(hbox(head, None, self.add, margins=(18, 16, 8, 4)))
        self.lists = QListWidget()
        self.lists.setObjectName("nav")
        self.lists.setItemDelegate(_Names(self.lists))
        self.lists.setMouseTracking(True)
        self.lists.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.lists.setAccessibleName("Playlists")
        self.lists.itemClicked.connect(lambda i: self.playlist.emit(i.data(ID)))
        self.lists.itemActivated.connect(lambda i: self.playlist.emit(i.data(ID)))
        self.lists.setContextMenuPolicy(Qt.CustomContextMenu)
        self.lists.customContextMenuRequested.connect(self._menu)
        lay.addWidget(self.lists, 1)

        self.queue_lbl, self.dl_lbl, self.bridge_lbl, self.av_lbl = QLabel(), QLabel(), QLabel(), QLabel()
        self.queue_bar = QProgressBar()
        self.queue_bar.setFixedHeight(4)
        foot = QWidget()
        foot.setObjectName("row")
        fl = QVBoxLayout(foot)
        fl.setContentsMargins(18, 10, 14, 8)
        fl.setSpacing(5)
        for w in (self.queue_lbl, self.queue_bar, self.dl_lbl, self.bridge_lbl, self.av_lbl):
            if isinstance(w, QLabel):
                w.setObjectName("small")
                w.setWordWrap(True)
            fl.addWidget(w)
        self.dl_lbl.linkActivated.connect(lambda _: self.page.emit("downloads"))
        self.bridge_lbl.linkActivated.connect(lambda _: self.page.emit("settings"))
        self.av_lbl.linkActivated.connect(lambda _: self.page.emit("settings"))
        lay.addWidget(foot)
        self.settings = QPushButton(icon("settings"), "  Settings")
        self.settings.setObjectName("ghost")
        self.settings.setCheckable(True)
        self.settings.setStyleSheet("text-align: left; padding: 8px 10px; margin: 0 8px;")
        self.settings.setIconSize(QSize(18, 18))
        self.settings.clicked.connect(lambda: self.page.emit("settings"))
        lay.addWidget(self.settings)
        self.reload()

    def reload(self) -> None:
        """Playlists, newest first, with "in library / all"."""
        rows = [(None, "All songs", *self.svc.db.q("SELECT COUNT(*), SUM(status='in_library') FROM tracks")[0])]
        rows += [tuple(r) for r in self.svc.db.q(
            "SELECT p.id, p.name, COUNT(t.id), SUM(t.status='in_library') FROM playlists p LEFT JOIN playlist_tracks pt "
            "ON pt.playlist_id=p.id LEFT JOIN tracks t ON t.id=pt.track_id GROUP BY p.id ORDER BY p.id DESC")]
        same = [self.lists.item(i).data(ID) for i in range(self.lists.count())] == [r[0] for r in rows]
        if not same:
            current = self.lists.currentItem().data(ID) if self.lists.currentItem() else -1
            self.lists.clear()
            for r in rows:
                i = QListWidgetItem()
                i.setData(ID, r[0])
                self.lists.addItem(i)
                if r[0] == current:
                    self.lists.setCurrentItem(i)
        for n, (_, name, total, done) in enumerate(rows):
            i = self.lists.item(n)
            count = "" if not total else f"all {total}" if done == total else f"{done or 0} of {total}"
            if i.text() != name or i.data(COUNT) != count:
                i.setText(name)
                i.setData(COUNT, count)
                i.setToolTip(f"{name}\n{done or 0} of {total} songs are in your library")

    def select(self, page: str, playlist_id: int | None = None) -> None:
        self.nav.setCurrentRow(NAV.index(page) if page in NAV else -1)
        self.settings.setChecked(page == "settings")
        row = -1
        if page == "playlist":
            row = next((i for i in range(self.lists.count()) if self.lists.item(i).data(ID) == playlist_id), 0)
        self.lists.setCurrentRow(row)

    def set_count(self, page: str, n: int) -> None:
        self.nav.item(NAV.index(page)).setText(LABELS[page] + (f"  ({n})" if n else ""))

    def _menu(self, pos):
        i = self.lists.itemAt(pos)
        pid = i.data(ID) if i else None
        if pid is None:
            return
        m = QMenu(self)
        m.addAction("Send to rekordbox…", lambda: self.send.emit(pid))
        m.addAction("Rename…", lambda: self.rename.emit(pid))
        m.addAction("Delete…", lambda: self.delete.emit(pid))
        m.exec(self.lists.viewport().mapToGlobal(pos))
