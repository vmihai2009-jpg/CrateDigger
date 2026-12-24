"""Downloads page: every download in one list, with its progress, why it stopped, and what can be done about it."""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QApplication, QComboBox, QLabel, QMenu, QMessageBox, QPushButton, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget)

from ..core.db import loads
from ..core.library import display_artist
from . import theme
from .common import (PLAY_COL, Col, DictTableModel, fmt_size, hbox, make_table, open_path, reveal_in_finder, selected_rows,
                     set_rows_keep)
from .player import add_play_buttons, song

# What Nicotine+ and the sharers' programs report, in plain words
REASONS = {
    "File not shared.": "this person no longer shares the file",
    "Banned": "this person has blocked you",
    "Pending shutdown.": "this person is going offline",
    "Too many files": "this person's queue for you is full",
    "Too many megabytes": "this person's queue for you is full",
    "User logged off": "this person went offline",
    "Connection closed": "the connection dropped",
    "Connection timeout": "this person did not answer",
    "Download folder error": "Nicotine+ cannot write to its downloads folder",
    "Local file error": "Nicotine+ cannot write the file",
    "File read error.": "this person's program could not read the file",
    "Filtered": "a download filter in Nicotine+ refused it",
}


def reason(status: str | None) -> str:
    s = (status or "").strip()
    return REASONS.get(s) or REASONS.get(s + ".") or next(
        (v for k, v in REASONS.items() if k.startswith("Too many") and s.startswith(k)), s or "no reason given")


def status_text(r) -> str:
    """A download's state in one plain sentence."""
    st, dl = r["state"], r["dl_status"] or ""
    if st == "failed":
        return f"Failed: {reason(dl)}. Trying again shortly"
    if st == "abandoned":
        return dl if dl.startswith("Finished") else f"Failed: {reason(dl)}"
    if st == "cancelled":
        return dl or "Cancelled"
    if st == "downloaded":
        return "Finished, waiting for your approval"
    if dl == "Transferring":
        return f"Downloading {r['dl_percent'] or 0}%"
    if dl == "Paused":
        return "Paused in Nicotine+"
    if dl == "Getting status":
        return "Contacting the sharer"
    if dl == "Queued":
        return "Waiting in this person's queue" + (f" (place {r['dl_place']})" if r["dl_place"] else "")
    return "Waiting for Nicotine+"


def status_color(r) -> str | None:
    return {"active": theme.WARN if r["state"] == "failed" or r["dl_status"] == "Paused" else theme.INFO,
            "finished": theme.OK, "stopped": theme.BAD if r["state"] == "abandoned" else theme.MUTED}[r["group"]]


ORDER = {"active": 0, "stopped": 1, "finished": 2}
DL_COLS = [
    PLAY_COL,
    Col("Title", "title", width=230, fill=True),
    Col("Artist", "artists", fmt=lambda r: display_artist(r["artists"] or ""), width=150),
    Col("Status", "state", fmt=status_text, dot=status_color, tip=status_text, width=290,
        sort=lambda r: f"{ORDER[r['group']]}{100 - (r['dl_percent'] or 0):03d}{status_text(r)}"),
    Col("From", "username", width=110, tip=lambda r: "The person sharing this file"),
    Col("Quality", "quality_tier", fmt=lambda r: (loads(r["score_detail"], {}) or {}).get("quality")
        or (r["ext"] or "").upper(), sort=lambda r: r["quality_tier"] or 99, width=80),
    Col("Size", "size", fmt=lambda r: fmt_size(r["size"]), sort=lambda r: r["size"] or 0, width=80, align="right"),
    Col("Playlist", "playlists", width=130),
]
STATUS_COL = 3


class ProgressDelegate(QStyledItemDelegate):
    """Draws a thin progress bar under the status of a running transfer."""

    def paint(self, p, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        (opt.widget.style() if opt.widget else QApplication.style()).drawControl(QStyle.CE_ItemViewItem, opt, p, opt.widget)
        proxy = index.model()
        r = proxy.sourceModel().rows[proxy.mapToSource(index).row()]
        if r["dl_status"] == "Transferring" and r["group"] == "active":
            box = QRectF(option.rect).adjusted(8, option.rect.height() - 5, -8, -2)
            p.fillRect(box, QColor(theme.BG3))
            box.setWidth(box.width() * (r["dl_percent"] or 0) / 100)
            p.fillRect(box, QColor(theme.INFO))


# what the list says when it is empty, for each choice under Show
NOTHING = ["Nothing is downloading.", "Nothing is downloading.", "No download has stopped.", "Nothing has finished yet.",
           "No downloads."]


class DownloadsPage(QWidget):
    changed = Signal()
    open_track = Signal(int)

    def __init__(self, svc, player, parent=None):
        super().__init__(parent)
        self.svc = svc
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 22, 26, 8)
        lay.setSpacing(12)
        title = QLabel("Downloads")
        title.setObjectName("h1")
        self.show_box = QComboBox()
        for text, groups in (("Running and stopped", ("active", "stopped")), ("Running", ("active",)),
                             ("Stopped", ("stopped",)), ("Finished", ("finished",)),
                             ("Everything", ("active", "stopped", "finished"))):
            self.show_box.addItem(text, groups)
        self.show_box.currentIndexChanged.connect(self.apply_filter)
        lay.addWidget(hbox(title, None, QLabel("Show"), self.show_box))

        self.b_cancel = QPushButton("Cancel")
        self.b_cancel.setToolTip("Stop the download and take it off Nicotine+'s list")
        self.b_cancel.clicked.connect(self.cancel)
        self.b_other = QPushButton("Try another copy")
        self.b_other.setToolTip("Give up on this copy and fetch the next best one from someone else")
        self.b_other.clicked.connect(self.try_another)
        self.b_again = QPushButton("Ask again")
        self.b_again.setToolTip("Request the same file from the same person once more")
        self.b_again.clicked.connect(self.ask_again)
        self.b_choose = QPushButton("Choose a copy…")
        self.b_choose.setToolTip("See every copy that was found and pick one yourself")
        self.b_choose.clicked.connect(self.choose)
        self.b_remove = QPushButton("Remove from list")
        self.b_remove.setToolTip("Tidy this list. The track stays in its playlist and files are not touched")
        self.b_remove.clicked.connect(self.dismiss)
        nico = QPushButton("Open Nicotine+")
        nico.clicked.connect(lambda: open_path("/Applications/Nicotine+.app"))
        self.count = QLabel()
        self.count.setObjectName("muted")
        self.hint = QLabel("Select a download to cancel it, try another copy or ask again.")
        self.hint.setObjectName("muted")
        bar = hbox(self.b_cancel, self.b_other, self.b_again, self.b_choose, self.b_remove, self.hint, None, self.count, nico)
        bar.setMinimumHeight(36)
        lay.addWidget(bar)
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        lay.addWidget(self.notice)

        self.model = DictTableModel(DL_COLS)
        self.view, self.proxy = make_table(self.model)
        self.view.setItemDelegateForColumn(STATUS_COL, ProgressDelegate(self.view))
        add_play_buttons(self.view, self.proxy, player,
                         lambda r: song(r["track_id"], r["artists"], r["title"],
                                        r["local_path"] if r["group"] == "finished" else None))
        self.view.sortByColumn(STATUS_COL, Qt.AscendingOrder)
        self.view.selectionModel().selectionChanged.connect(lambda *_: self._update_buttons())
        self.view.doubleClicked.connect(lambda i: i.column() and self.choose())
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self.menu)
        lay.addWidget(self.view, 1)
        self.empty = QLabel()
        self.empty.setObjectName("muted")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.linkActivated.connect(lambda i: self.show_box.setCurrentIndex(int(i)))
        lay.addWidget(self.empty, 1)
        self._update_buttons()

    # ------------------------------------------------------------ data
    def refresh(self):
        set_rows_keep(self.view, self.proxy, self.svc.downloads())
        st = self.svc.bridge.status()
        waiting = any(r["group"] == "active" for r in self.model.rows) and not st.logged_in
        self.notice.setVisible(waiting)
        self.notice.setText(f"<span style='color:{theme.WARN}'>Nothing can download right now.</span> {st.message}.")
        self.apply_filter()

    def show_track(self, track_id: int):
        self.show_box.setCurrentIndex(0)
        self.refresh()
        for i, r in enumerate(self.model.rows):
            if r["track_id"] == track_id:
                idx = self.proxy.mapFromSource(self.model.index(i, 0))
                self.view.selectRow(idx.row())
                self.view.scrollTo(idx)

    def apply_filter(self):
        groups = self.show_box.currentData()
        self.proxy.predicate = lambda r: r["group"] in groups
        self.proxy.invalidate()
        n = {g: sum(r["group"] == g for r in self.model.rows) for g in ORDER}
        self.count.setText(f"{n['active']} running · {n['stopped']} stopped · {n['finished']} finished")
        shown = self.proxy.rowCount() > 0
        rest = [f"<br><br><a style='color:{theme.INFO}' href='{i}'>Show {n[g]} {g_text}</a>" for i, g, g_text in
                ((1, "active", "running"), (2, "stopped", "stopped"), (3, "finished", "finished")) if n[g] and not shown]
        self.view.setVisible(shown)
        self.empty.setVisible(not shown)
        self.empty.setText("No downloads yet.\n\nOpen a playlist on the left, find its songs and press Download." if not self.model.rows else
                           f"{NOTHING[self.show_box.currentIndex()]}{''.join(rest)}")
        self._update_buttons()

    def _rows(self, *groups):
        return [r for r in selected_rows(self.view, self.proxy) if not groups or r["group"] in groups]

    def _update_buttons(self):
        rows = self._rows()
        self.b_cancel.setEnabled(any(r["group"] == "active" for r in rows))
        self.b_other.setEnabled(any(r["group"] in ("active", "stopped") for r in rows))
        self.b_again.setEnabled(any(r["group"] == "stopped" for r in rows))
        self.b_choose.setEnabled(len(rows) == 1)
        self.b_remove.setEnabled(any(r["group"] != "active" for r in rows))
        for b in (self.b_cancel, self.b_other, self.b_again, self.b_choose, self.b_remove):
            b.setVisible(b.isEnabled())     # only what can be done with the selected ones
        self.hint.setVisible(not rows and self.proxy.rowCount() > 0)

    # ------------------------------------------------------------ actions
    def _after(self):
        self.refresh()
        self.changed.emit()

    def cancel(self):
        for r in self._rows("active"):
            self.svc.cancel_download(r["id"])
        self._after()

    def _connected(self) -> bool:
        st = self.svc.bridge.status()
        if not st.logged_in:
            QMessageBox.warning(self, "Nicotine+ not connected", st.message)
        return st.logged_in

    def try_another(self):
        if not self._connected():
            return
        none = [f"{display_artist(r['artists'])} - {r['title']}" for r in self._rows("active", "stopped")
                if self.svc.try_another_copy(r["id"]) is None]
        self._after()
        if none:
            QMessageBox.information(self, "No other copy", "There is no other safe match of 85 or more for:\n\n"
                                    + "\n".join("• " + n for n in none[:15])
                                    + "\n\nUse “Choose a copy…” to pick a weaker match, or search for the track again.")

    def ask_again(self):
        if not self._connected():
            return
        for r in self._rows("stopped"):
            if self.svc.authorization_for(r["id"]) is not None:
                self.svc.retry_same(r["id"])
        self._after()

    def dismiss(self):
        for r in self._rows("stopped", "finished"):
            self.svc.dismiss_download(r["id"])
        self._after()

    def choose(self):
        rows = self._rows()
        if rows:
            self.open_track.emit(rows[0]["track_id"])

    def menu(self, pos):
        rows = self._rows()
        if not rows:
            return
        m = QMenu(self)
        for b in (self.b_cancel, self.b_other, self.b_again, self.b_choose, self.b_remove):
            m.addAction(b.text(), b.click).setEnabled(b.isEnabled())
        if rows[0]["local_path"]:
            m.addSeparator()
            m.addAction("Open folder", lambda: reveal_in_finder(rows[0]["local_path"]))
        m.exec(self.view.viewport().mapToGlobal(pos))
