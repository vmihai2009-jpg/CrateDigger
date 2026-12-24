"""Reusable UI pieces: a fast list-of-dicts table model, workers, small widgets."""
from __future__ import annotations

import logging
import subprocess
import traceback
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import (QAbstractTableModel, QEvent, QModelIndex, QObject, QRunnable, QSortFilterProxyModel, Qt,
                            QThreadPool, QTimer, Signal)
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QMenu, QPushButton, QTableView, QWidget

from . import theme

log = logging.getLogger(__name__)
SORT_ROLE = Qt.UserRole + 1


@dataclass
class Col:
    header: str
    key: str
    fmt: Callable[[dict], Any] | None = None     # display text
    sort: Callable[[dict], Any] | None = None    # sort value
    color: Callable[[dict], str | None] | None = None
    tip: Callable[[dict], str | None] | None = None
    width: int | None = None
    align: str = "left"
    editable: bool = False
    dot: Callable[[dict], str | None] | None = None   # colour of a dot before the text
    fill: bool = False      # takes the width that the other columns leave
    hidden: bool = False    # not shown until the user asks for it (right-click the headers)


PLAY_COL = Col("", "play", fmt=lambda r: "", width=40, tip=lambda r: "Play")  # see player.add_play_buttons


class DictTableModel(QAbstractTableModel):
    edited = Signal(dict, str, object)  # row, key, new value

    def __init__(self, cols: list[Col], parent=None):
        super().__init__(parent)
        self.cols = cols
        self.rows: list[dict] = []

    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return len(self.cols)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.cols[section].header
        if orientation == Qt.Horizontal and role == Qt.TextAlignmentRole:
            return int((Qt.AlignRight if self.cols[section].align == "right" else Qt.AlignLeft) | Qt.AlignVCenter)
        return None

    def flags(self, index):
        f = Qt.ItemIsEnabled | Qt.ItemIsSelectable
        if self.cols[index.column()].editable:
            f |= Qt.ItemIsEditable
        return f

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        c = self.cols[index.column()]
        if role in (Qt.DisplayRole, Qt.EditRole):
            if role == Qt.EditRole and c.editable:
                v = row.get(c.key)
                return "" if v is None else str(v)
            v = c.fmt(row) if c.fmt else row.get(c.key)
            return "" if v is None else str(v)
        if role == SORT_ROLE:
            v = c.sort(row) if c.sort else (c.fmt(row) if c.fmt else row.get(c.key))
            if v is None:
                return -1e18 if c.align == "right" else ""
            return v
        if role == Qt.DecorationRole and c.dot:
            col = c.dot(row)
            if col:
                from .icons import pixmap
                return pixmap("dot", col, 16)
            return None
        if role == Qt.ForegroundRole and c.color:
            col = c.color(row)
            return QColor(col) if col else None
        if role == Qt.ToolTipRole and c.tip:
            return c.tip(row)
        if role == Qt.TextAlignmentRole:
            return int((Qt.AlignRight if c.align == "right" else Qt.AlignCenter if c.align == "center" else Qt.AlignLeft)
                       | Qt.AlignVCenter)
        return None

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.EditRole or not index.isValid():
            return False
        row = self.rows[index.row()]
        c = self.cols[index.column()]
        if str(row.get(c.key) or "") == str(value):
            return False
        self.edited.emit(row, c.key, value)
        return True


class SortProxy(QSortFilterProxyModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSortRole(SORT_ROLE)
        self.predicate: Callable[[dict], bool] | None = None

    def lessThan(self, a, b):
        va, vb = a.data(SORT_ROLE), b.data(SORT_ROLE)
        try:
            return va < vb
        except TypeError:
            return str(va) < str(vb)

    def filterAcceptsRow(self, source_row, source_parent):
        if self.predicate is None:
            return True
        return self.predicate(self.sourceModel().rows[source_row])


class _Fill(QObject):
    """Shares the room that is left among the columns marked fill, so that a list needs no sideways scrolling."""
    LEAST = 100

    def __init__(self, view: QTableView, cols: list[int]):
        super().__init__(view)
        self.view, self.cols, self._busy = view, cols, False
        view.horizontalHeader().sectionResized.connect(self.fit)
        view.horizontalHeader().geometriesChanged.connect(self.fit)

    def fit(self, *_) -> None:
        if self._busy:
            return
        self._busy = True
        h = self.view.horizontalHeader()
        cols = [c for c in self.cols if not h.isSectionHidden(c)]
        room = self.view.viewport().width() - sum(h.sectionSize(i) for i in range(h.count()) if i not in cols)
        room = max(room - self.LEAST * len(cols), 0)
        for n, c in enumerate(cols):    # the first one, the title, gets the most
            share = room if len(cols) == 1 else room * 3 // 5 if n == 0 else room - room * 3 // 5
            h.resizeSection(c, self.LEAST + share)
        self.view.updateGeometries()    # or the scroll bar stays as it was
        self._busy = False

    def eventFilter(self, _, e):
        if e.type() in (QEvent.Resize, QEvent.Show):
            QTimer.singleShot(0, self, self.fit)
        return False


def make_table(model: DictTableModel, multi=True) -> tuple[QTableView, SortProxy]:
    proxy = SortProxy()
    proxy.setSourceModel(model)
    view = QTableView()
    view.setModel(proxy)
    view.setSortingEnabled(True)
    view.setSelectionBehavior(QAbstractItemView.SelectRows)
    view.setSelectionMode(QAbstractItemView.ExtendedSelection if multi else QAbstractItemView.SingleSelection)
    view.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
    view.verticalHeader().setVisible(False)
    view.verticalHeader().setDefaultSectionSize(36)
    view.setShowGrid(False)
    view.setWordWrap(False)
    view.setTextElideMode(Qt.ElideRight)
    h = view.horizontalHeader()
    h.setSectionResizeMode(QHeaderView.Interactive)
    fill = [i for i, c in enumerate(model.cols) if c.fill]
    h.setStretchLastSection(not fill)   # before hiding any: a stretched one that is hidden keeps taking up room
    h.setHighlightSections(False)
    for i, c in enumerate(model.cols):
        if c.width:
            view.setColumnWidth(i, c.width)
        view.setColumnHidden(i, c.hidden)
    if fill:
        view.installEventFilter(_Fill(view, fill))
    if model.cols[0] is PLAY_COL:
        h.setSectionResizeMode(0, QHeaderView.Fixed)
        view.sortByColumn(-1, Qt.AscendingOrder)
    view.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
    view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    h.setContextMenuPolicy(Qt.CustomContextMenu)
    h.customContextMenuRequested.connect(lambda pos: column_menu(view, model, h.mapToGlobal(pos)))
    return view, proxy


def column_menu(view: QTableView, model: DictTableModel, at) -> None:
    """Choose which columns to see."""
    m = QMenu(view)
    m.addSection("Columns")
    for i, c in enumerate(model.cols):
        if c.header:
            a = m.addAction(c.header)
            a.setCheckable(True)
            a.setChecked(not view.isColumnHidden(i))
            a.toggled.connect(lambda on, i=i, c=c: (view.setColumnHidden(i, not on),
                                                    on and view.columnWidth(i) < 20 and view.setColumnWidth(i, c.width or 100)))
    m.exec(at)


def visible_rows(proxy: SortProxy) -> list[dict]:
    """The rows on screen, in the order shown: the filter applies."""
    return [proxy.sourceModel().rows[proxy.mapToSource(proxy.index(i, 0)).row()] for i in range(proxy.rowCount())]


def is_editing(view: QTableView) -> bool:
    return view.state() == QAbstractItemView.State.EditingState


def set_rows_keep(view: QTableView, proxy: SortProxy, rows: list[dict], key: str = "id") -> None:
    """Replace the rows without losing the selection, the scroll position or the order the user sorted by."""
    sel = {r[key] for r in selected_rows(view, proxy)}
    x, y = view.horizontalScrollBar().value(), view.verticalScrollBar().value()
    sm = view.selectionModel()
    blocked = sm.blockSignals(True)
    model = proxy.sourceModel()
    model.set_rows(rows)
    if sel:
        for i, r in enumerate(rows):
            if r[key] in sel:
                idx = proxy.mapFromSource(model.index(i, 0))
                if idx.isValid():
                    sm.select(idx, sm.SelectionFlag.Select | sm.SelectionFlag.Rows)
    sm.blockSignals(blocked)
    view.viewport().update()
    view.horizontalScrollBar().setValue(x)
    view.verticalScrollBar().setValue(y)


def selected_rows(view: QTableView, proxy: SortProxy) -> list[dict]:
    rows = sorted({proxy.mapToSource(i).row() for i in view.selectionModel().selectedRows()})
    return [proxy.sourceModel().rows[r] for r in rows]


# ------------------------------------------------------------------ background work
class _Signals(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(int, int, str)


class Worker(QRunnable):
    """Run fn(*args, progress=cb) in the global thread pool; signals arrive on the UI thread."""

    def __init__(self, fn, *args, with_progress=False, **kw):
        super().__init__()
        self.fn, self.args, self.kw = fn, args, kw
        self.signals = _Signals()
        self.with_progress = with_progress
        self.cancelled = False

    def run(self):
        try:
            if self.with_progress:
                self.kw["progress"] = lambda i, n, msg="": self.signals.progress.emit(i, n, msg)
            self.signals.done.emit(self.fn(*self.args, **self.kw))
        except Exception as e:
            log.error("background task failed: %s\n%s", e, traceback.format_exc())
            self.signals.failed.emit(str(e))


# Workers (and their signal objects) must stay alive until their result has been delivered on the UI thread;
# if Python frees them while a queued signal is pending, Qt crashes (segfault in shiboken).
_ACTIVE: set = set()


def run_bg(fn, *args, on_done=None, on_fail=None, on_progress=None, **kw) -> Worker:
    w = Worker(fn, *args, with_progress=on_progress is not None, **kw)
    w.setAutoDelete(False)  # Python owns the runnable
    _ACTIVE.add(w)

    def release(*_):
        QTimer.singleShot(0, lambda: _ACTIVE.discard(w))  # after all slots for this emission have run

    if on_done:
        w.signals.done.connect(on_done)
    if on_fail:
        w.signals.failed.connect(on_fail)
    if on_progress:
        w.signals.progress.connect(on_progress)
    w.signals.done.connect(release)
    w.signals.failed.connect(release)
    QThreadPool.globalInstance().start(w)
    return w


# ------------------------------------------------------------------ widgets
class ElidedLabel(QLabel):
    """A one-line label that ends in … when there is no room, instead of pushing its neighbours away."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full = ""
        self.setTextFormat(Qt.PlainText)
        self.setText(text)

    def setText(self, text: str) -> None:
        self._full = text
        self._fit()

    def _fit(self) -> None:
        super().setText(self.fontMetrics().elidedText(self._full, Qt.ElideRight, max(self.width(), 10)))
        super().setToolTip(self._full)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()

    def minimumSizeHint(self):
        s = super().minimumSizeHint()
        s.setWidth(10)
        return s

    def full_text(self) -> str:
        return self._full


def hbox(*widgets, spacing=8, margins=(0, 0, 0, 0), stretch_at: int | None = None) -> QWidget:
    w = QWidget()
    w.setObjectName("row")
    lay = QHBoxLayout(w)
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    for i, x in enumerate(widgets):
        if x is None:
            lay.addStretch(1)
        else:
            lay.addWidget(x)
    return w


def button(text: str, fn, tip: str = "", kind: str = "") -> QPushButton:
    b = QPushButton(text)
    b.setObjectName(kind)
    b.setToolTip(tip)
    b.clicked.connect(lambda: fn())
    return b


def set_look(w: QWidget, name: str, value: str) -> None:
    """Set a property the style sheet looks at."""
    if w.property(name) != value:
        w.setProperty(name, value)
        w.style().unpolish(w)
        w.style().polish(w)


def reveal_in_finder(path: str) -> None:
    subprocess.Popen(["open", "-R", path])


def open_path(path: str) -> None:
    subprocess.Popen(["open", path])


def fmt_dur(s: float | None) -> str:
    if not s:
        return ""
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def fmt_size(n: int | None) -> str:
    if not n:
        return ""
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GB"
    return f"{n / (1 << 20):.1f} MB"


def score_color(score) -> str | None:
    if score is None:
        return None
    return theme.OK if score >= 85 else theme.WARN if score >= 60 else theme.BAD


# ------------------------------------------------------------------ daily virus-definition update gate
def needs_fresh_av(method):
    """Decorator for UI actions that fetch tracks (search, download, scan).

    On the first such action of a calendar day, freshclam runs first (in the background, with a progress
    dialog); the action continues when it finishes. Later actions that day run immediately.
    """
    import functools

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        from PySide6.QtWidgets import QMessageBox, QProgressDialog

        from ..core.security import signatures_updated_today, skip_updates, update_signatures_if_new_day
        if signatures_updated_today():
            return method(self, *args, **kwargs)
        dlg = QProgressDialog("Updating virus definitions before fetching tracks…\n(first time today)", "Continue without waiting", 0, 0, self)
        dlg.setWindowTitle("CrateDigger")
        dlg.setMinimumDuration(0)
        dlg.setWindowModality(Qt.WindowModal)
        dlg.show()

        waiting = [True]

        def go_on(problem: str = ""):
            if not waiting:
                return  # the user went on already
            waiting.clear()
            dlg.close()
            if problem:
                skip_updates(1)  # files are still scanned, with the definitions there are; try again in an hour
                QMessageBox.warning(self, "Virus definitions not updated", problem)
            method(self, *args, **kwargs)

        def skip():
            if waiting:
                skip_updates(1)
                go_on()
        dlg.canceled.connect(skip)
        self._av_worker = run_bg(update_signatures_if_new_day, on_done=lambda res: go_on("" if res.ok else res.message),
                                 on_fail=go_on)

    return wrapper
