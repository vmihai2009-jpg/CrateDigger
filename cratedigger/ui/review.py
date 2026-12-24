"""Review page: approve or reject the files that arrived, and choose a copy where the app could not decide."""
from __future__ import annotations

import html
import logging
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QInputDialog, QLabel,
                               QLineEdit, QMenu, QMessageBox, QProgressBar, QPushButton, QScrollArea, QSplitter,
                               QTextBrowser, QVBoxLayout, QWidget)

from ..core.db import loads
from ..core.service import AUTH_BASES
from ..core.text import path_parts
from . import theme
from .common import (PLAY_COL, Col, DictTableModel, ElidedLabel, button, fmt_dur, fmt_size, hbox, make_table, needs_fresh_av,
                     reveal_in_finder, run_bg, score_color, selected_rows, set_rows_keep)
from .icons import icon
from .player import FILE, PREVIEW, add_play_buttons, open_elsewhere, same, song
from .playlist import STATUS_COLORS as TRACK_COLORS, plain_status, status_key, track_rows

log = logging.getLogger(__name__)
SKIP_S = 30             # what the arrow keys jump
START = -1 / 3          # listening begins a third into the song, past the intro


def _quality(r):
    return (loads(r["score_detail"], {}) or {}).get("quality") or (r["ext"] or "").upper()


def _kbps(r):
    if r["bitrate"]:
        return r["bitrate"]
    d = loads(r["score_detail"], {}) or {}
    return d.get("implied_kbps")


def _dur(r):
    d = (loads(r["score_detail"], {}) or {}).get("duration_diff_s")
    base = fmt_dur(r["duration_s"])
    return f"{base} ({d:+.0f}s)" if d is not None and abs(d) >= 1 else base


def _state(r):
    if r["state"] in ("queued_download", "downloading") and r["dl_status"]:
        pct = f" {r['dl_percent']}%" if r["dl_percent"] and r["dl_status"] == "Transferring" else ""
        return f"{r['dl_status']}{pct}"
    if r["state"] == "failed" and r["dl_status"]:
        return f"failed: {r['dl_status']}"
    return r["state"]


STATE_COLORS = {"selected": theme.READY, "rejected": theme.MUTED, "authorized": theme.INFO, "queued_download": theme.INFO,
                "downloading": theme.INFO, "downloaded": theme.OK, "failed": theme.BAD}

CAND_COLS = [
    Col("Score", "score", align="right", width=62, color=lambda r: score_color(r["score"])),
    Col("Where", "source", fmt=lambda r: "Soulseek" if r["source"] == "soulseek" else "On this Mac", width=80),
    Col("Version", "version", width=100),
    Col("Quality", "quality_tier", fmt=_quality, sort=lambda r: r["quality_tier"] or 99, width=80),
    Col("kbps", "bitrate", fmt=lambda r: _kbps(r) or "", sort=lambda r: _kbps(r) or 0, align="right", width=62,
        tip=lambda r: "reported by the sharer" if r["bitrate"] else "estimated from size ÷ duration"),
    Col("Rate", "sample_rate", fmt=lambda r: (f"{r['sample_rate'] / 1000:g}k" if r["sample_rate"] else "")
        + (f"/{r['bit_depth']}" if r["bit_depth"] else ""), width=70),
    Col("Length", "duration_s", fmt=_dur, sort=lambda r: r["duration_s"] or 0, width=86, align="right"),
    Col("Size", "size", fmt=lambda r: fmt_size(r["size"]), sort=lambda r: r["size"] or 0, width=66, align="right"),
    Col("User", "username", width=100),
    Col("Slot", "free_slot", fmt=lambda r: ("free" if r["free_slot"] else "busy") if r["source"] == "soulseek" else "",
        color=lambda r: theme.OK if r["free_slot"] else theme.MUTED, width=60),
    Col("Queue", "queue_len", align="right", width=68),
    Col("State", "state", fmt=_state, color=lambda r: STATE_COLORS.get(r["state"]), width=110),
    Col("Flags", "flags", fmt=lambda r: "; ".join(loads(r["flags"], []) or []),
        color=lambda r: theme.WARN if loads(r["flags"], []) else None,
        tip=lambda r: "\n".join(loads(r["flags"], []) or []) or None, width=220),
    Col("File", "path", fmt=lambda r: "/".join(r["path"].replace("\\", "/").split("/")[-2:]),
        tip=lambda r: r["path"], width=320),
]


def check_text(r) -> str:
    """What the automatic check said about a file that waits for approval."""
    f = r.get("file")
    if not f:
        return plain_status(r)
    if not f["exists"]:
        return "File is gone"
    if f["lf_id"] is None:
        return "Not checked yet"
    if f["av_status"] != "clean":
        return "Blocked by virus scan" if f["av_status"] in ("infected", "suspicious") else "Not virus-scanned"
    if f["verdict"] == "ok":
        return "Passed" if (f["score"] or 0) >= 85 else "Weak match"
    return "Warnings" if f["verdict"] == "warn" else "Poor quality"


def check_color(r):
    return {"Passed": theme.OK, "Not checked yet": theme.MUTED, "Warnings": theme.WARN, "Weak match": theme.WARN,
            "Not virus-scanned": theme.WARN}.get(check_text(r), theme.BAD) if r.get("file") \
        else TRACK_COLORS[status_key(r)]


LEFT_COLS = [
    PLAY_COL,
    Col("Title", "title", width=190, fill=True),
    Col("Check", "status", width=140, dot=check_color, fmt=check_text,
        tip=lambda r: "\n".join(loads((r.get("file") or {}).get("lf_flags"), []) or []) or None),
    Col("Artist", "artists", fmt=lambda r: r["artists"].replace(";", ", "), width=130),
    Col("Match", "best_score", align="right", width=60, fmt=lambda r: _score(r), color=lambda r: score_color(_score(r)),
        sort=lambda r: _score(r) if _score(r) is not None else -1, hidden=True),
    Col("Playlist", "playlists", width=120, hidden=True),
]


def _score(r):
    return r["file"]["score"] if r.get("file") else r["best_score"]


class PermissionDialog(QDialog):
    """Downloads need a recorded reason why the user may have these recordings. Nothing is filled in beforehand."""

    def __init__(self, intro: str, n: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Download")
        self.setMinimumWidth(620)
        lay = QVBoxLayout(self)
        info = QLabel(intro)
        info.setWordWrap(True)
        info.setTextFormat(Qt.RichText)
        lay.addWidget(info)
        form = QFormLayout()
        self.basis = QComboBox()
        self.basis.addItem("— choose —", "")
        for b in AUTH_BASES:
            self.basis.addItem(b, b)
        self.note = QLineEdit()
        self.note.setPlaceholderText("Licence link, permission, receipt… (recommended)")
        form.addRow("Why you may have " + ("it" if n == 1 else "them"), self.basis)
        form.addRow("Note", self.note)
        lay.addLayout(form)
        self.confirm = QCheckBox("I confirm I have permission to obtain "
                                 + ("this recording" if n == 1 else f"these {n} recordings"))
        lay.addWidget(self.confirm)
        bb = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.ok = bb.addButton("Download" if n == 1 else f"Download {n} songs", QDialogButtonBox.AcceptRole)
        self.ok.setObjectName("primary")
        self.confirm.toggled.connect(self._update)
        self.basis.currentIndexChanged.connect(self._update)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self._update()

    def _update(self, *_):
        self.ok.setEnabled(self.confirm.isChecked() and bool(self.basis.currentData()))

    def answer(self) -> tuple[str, str]:
        return self.basis.currentData(), self.note.text().strip()


class AuthorizeDialog(PermissionDialog):
    def __init__(self, cand, track, parent=None):
        super().__init__(
            f"<b>{html.escape(track['artists'].replace(';', ', '))} — {html.escape(track['title'])}</b><br>"
            f"<span style='color:{theme.MUTED}'>{html.escape(cand['path'])}<br>shared by "
            f"{html.escape(cand['username'] or '')}</span>", 1, parent)


class BulkAuthorizeDialog(PermissionDialog):
    """One permission, recorded per file, for several downloads."""

    def __init__(self, svc, plan, parent=None, left_out: str = ""):
        items = []
        for tid, c in plan[:20]:
            t = svc.db.one("SELECT artists, title FROM tracks WHERE id=?", (tid,))
            items.append(f"<tr><td>{html.escape(t['artists'].replace(';', ', '))} — {html.escape(t['title'])}&nbsp;&nbsp;</td>"
                         f"<td style='color:{theme.MUTED}'>{html.escape(_quality(c))} · match {c['score']} · from "
                         f"{html.escape(c['username'] or '')}</td></tr>")
        more = f"…and {len(plan) - 20} more<br>" if len(plan) > 20 else ""
        super().__init__(
            f"<b>The best copy of {len(plan)} song{'s' if len(plan) != 1 else ''}</b><table>{''.join(items)}</table>{more}"
            + (f"<br><b>Left out:</b><br>{html.escape(left_out).replace(chr(10), '<br>')}" if left_out else ""),
            len(plan), parent)


VIEWS = [("files", "To approve"), ("choose", "Choose a copy"), ("missing", "Not found"), ("all", "All songs")]
EMPTY = {
    "files": "Nothing is waiting for your approval.\n\nDownloads appear here when they finish.",
    "choose": "No song needs a choice from you.",
    "missing": "Every song you searched for was found.",
    "all": "No songs yet. Add a playlist first.",
}


class ReviewPage(QWidget):
    changed = Signal()
    show_download = Signal(int)

    def __init__(self, svc, player, parent=None):
        super().__init__(parent)
        self.svc, self.player = svc, player
        self._heard: dict | None = None     # the song the list last moved to because it plays
        self.playlist_id: int | None = None     # only the songs of this playlist
        self.track_id: int | None = None
        self._shown_track: int | None = None
        self._row = 0                       # where the user was in the list: the next track moves up into this row
        self._scope = "files"
        self._jobs: list[tuple[list[int], dict]] = []   # approvals waiting for the one that is running
        self._running = False
        self._stop = False
        self._undo: list[tuple[str, str, list]] = []    # (what, text, data), latest last
        self._rescored = False
        self.workers = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 22, 26, 8)
        lay.setSpacing(12)
        title = QLabel("Review")
        title.setObjectName("h1")
        self.tabs = {}
        group = QButtonGroup(self)
        for key, text in VIEWS:
            b = self.tabs[key] = QPushButton(text)
            b.setObjectName("tab")
            b.setCheckable(True)
            b.setAutoDefault(False)
            group.addButton(b)
            b.clicked.connect(lambda _=False, k=key: self.set_scope(k))
        self.tabs["files"].setChecked(True)
        self.scan_btn = button("Find files I already have", self.scan, "Look through your downloads folders and the music you "
                               "already have (see Settings) for songs that match your playlists. Nothing there is changed; "
                               "matches appear under “To approve”.")
        lay.addWidget(hbox(title, None, self.scan_btn))
        self.only = ElidedLabel()
        self.only.setObjectName("muted")
        self.b_everywhere = button("Show all playlists", self.show_everything, kind="ghost")
        lay.addWidget(hbox(*self.tabs.values(), None, self.only, self.b_everywhere, spacing=4))

        # result bar: what just happened, progress, stop, undo
        self.result = QLabel()
        self.progress = QProgressBar()
        self.progress.setFixedWidth(180)
        self.b_stop = QPushButton("Stop")
        self.b_stop.setToolTip("Finish the current file, then stop. What was added so far stays")
        self.b_stop.clicked.connect(self.stop)
        self.b_undo = QPushButton("Undo")
        self.b_undo.clicked.connect(self.undo)
        self.b_every = QPushButton("Approve all")
        self.b_every.setToolTip("Add every file in this list, also those with warnings or a weak match. Only files that "
                                "fail the virus scan or are already in your library stay out. Undo takes them all back")
        self.b_every.clicked.connect(lambda: self.approve_every())
        self.b_all = QPushButton("Approve only those that pass")
        self.b_all.setToolTip("Add every file that is virus-free, has no quality warnings and clearly matches its track "
                              "(85 or more). The rest stay here for you to decide")
        self.b_all.clicked.connect(lambda: self.approve_all())
        self.blocked = QLabel()
        self.blocked.setObjectName("muted")
        lay.addWidget(hbox(self.b_every, self.b_all, self.blocked, self.progress, self.b_stop, self.result, self.b_undo, None))

        split = self.split = QSplitter(Qt.Horizontal)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(10)
        self.tmodel = DictTableModel(LEFT_COLS)
        self.tview, self.tproxy = make_table(self.tmodel)
        add_play_buttons(self.tview, self.tproxy, player, self._song_of, START, space=False)
        self.tview.selectionModel().selectionChanged.connect(self._track_changed)
        self.tview.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tview.customContextMenuRequested.connect(self.track_menu)
        self.empty = QLabel()
        self.empty.setObjectName("muted")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        ll.addWidget(self.tview, 1)
        ll.addWidget(self.empty, 1)
        left.setMinimumWidth(300)
        split.addWidget(left)

        right = self.card = QWidget()
        right.setObjectName("card")
        right.setAttribute(Qt.WA_StyledBackground)
        rl = QVBoxLayout(right)
        rl.setContentsMargins(20, 18, 20, 14)
        rl.setSpacing(12)
        self.header = QLabel("Select a song")
        self.header.setTextFormat(Qt.RichText)
        self.header.setWordWrap(True)
        rl.addWidget(self.header)
        self.verdict = QLabel()
        self.verdict.setTextFormat(Qt.RichText)
        self.verdict.setWordWrap(True)
        rl.addWidget(self.verdict)

        self.b_play = button("Play", self.preview_file, "Listen, starting a third into the song (Space)")
        self.b_play.setMinimumWidth(100)
        self.b_original = button("Official version", self.play_original, "Hear the official 30-second preview, to check that "
                                 "this is the right song and version")
        self.b_approve = button("Approve", self.approve, "Add to your library, even with warnings: you decide (A or Return). "
                                "The file is virus-scanned first", "primary")
        self.b_dl = button("Download this copy…", self.download, "Fetch the selected copy (Return)", "primary")
        self.b_reject = button("Reject", self.reject, "Not this one (R or Delete)")
        rl.addWidget(hbox(self.b_play, self.b_original, None, self.b_reject, self.b_approve, self.b_dl))
        self.b_more = QPushButton("Other copies and details")
        self.b_more.setObjectName("ghost")
        self.b_more.setCheckable(True)
        self.b_more.toggled.connect(self._show_more)
        self.b_research = button("Search again…", self.research, "Search Soulseek again, with other words if you like", "ghost")
        self.show_hidden = QCheckBox("Also weak and identical copies")
        self.show_hidden.toggled.connect(self.load_candidates)
        rl.addWidget(hbox(self.b_more, self.b_research, None, self.show_hidden))

        self.cmodel = DictTableModel(CAND_COLS)
        self.cview, self.cproxy = make_table(self.cmodel)
        self.cview.selectionModel().selectionChanged.connect(self._cand_changed)
        self.cview.setContextMenuPolicy(Qt.CustomContextMenu)
        self.cview.customContextMenuRequested.connect(self.menu)
        csplit = self.more = QSplitter(Qt.Vertical)
        csplit.addWidget(self.cview)
        self.detail = QTextBrowser()
        self.detail.setOpenLinks(False)
        self._detail_html = ""
        csplit.addWidget(self.detail)
        csplit.setSizes([260, 200])
        rl.addWidget(csplit, 4)
        rl.addStretch(1)
        split.addWidget(right)
        split.setSizes([520, 620])
        split.setChildrenCollapsible(False)
        lay.addWidget(split, 1)
        hint = QLabel("Space plays or pauses, ← and → jump 30 seconds, A approves, R rejects. Decide while a song plays and "
                      "the next one starts.")
        hint.setObjectName("small")
        lay.addWidget(hint)
        player.changed.connect(self._player_changed)

        for keys, fn in ((("Space",), self.preview_file), (("A",), self.approve), (("Return", "Enter"), self._main_action),
                         (("R", "Delete", "Backspace"), self.reject),
                         (("Left",), lambda: self.skip(-SKIP_S)), (("Right",), lambda: self.skip(SKIP_S))):
            for k in keys:
                QShortcut(QKeySequence(k), self, activated=lambda f=fn: f(),
                          context=Qt.WidgetWithChildrenShortcut)
        self._show_result()
        self._show_more(False)
        self._update_buttons()

    # ------------------------------------------------------------ loading
    def set_scope(self, scope: str):
        if (scope == "choose") != (self._scope == "choose"):
            self.b_more.setChecked(scope == "choose")   # there, the copies are what it is about
        self._scope = scope
        self.tabs[scope].setChecked(True)
        self._row = 0
        self.tview.clearSelection()
        self.track_id = None
        self.refresh()

    def show_everything(self):
        self.playlist_id = None
        self.refresh()

    @staticmethod
    def _scope_of(r) -> str:
        if r["file"]:
            return "files"
        return {"choose": "choose", "missing": "missing", "dl_failed": "choose" if r["best_score"] else "missing"}.get(
            status_key(r), "")

    def _show_more(self, on: bool) -> None:
        self.more.setVisible(on)
        self.show_hidden.setVisible(on)

    def refresh(self):
        if not self._rescored:
            self._rescored = True
            try:  # scores saved by older versions could be too low (title counted twice when tags were read)
                self.svc.rescore_waiting_files()
            except Exception:
                log.exception("could not re-score the waiting files")
        files = {f["track_id"]: f for f in self.svc.pending_files()}
        busy = {cid for cids, _ in self._jobs for cid in cids}
        name = self.svc.db.scalar("SELECT name FROM playlists WHERE id=?", (self.playlist_id,)) if self.playlist_id else None
        if name is None:
            self.playlist_id = None
        self.only.setVisible(name is not None)
        self.b_everywhere.setVisible(name is not None)
        self.only.setFixedWidth(min(170, self.only.fontMetrics().horizontalAdvance(f"Only “{name}”") + 6))
        self.only.setText(f"Only “{name}”")
        rows = track_rows(self.svc.db, self.svc.settings.min_match_score, self.playlist_id)
        count = dict.fromkeys(self.tabs, 0)
        shown = []
        for r in rows:
            r["file"] = files.get(r["id"])
            scope = self._scope_of(r)
            if scope == "files" and r["file"]["cid"] in busy:
                continue  # approved a moment ago, being checked now
            count["all"] += 1
            if scope:
                count[scope] += 1
            if self._scope in ("all", scope):
                shown.append(r)
        for key, text in VIEWS:
            self.tabs[key].setText(f"{text} ({count[key]})" if count[key] else text)
        set_rows_keep(self.tview, self.tproxy, shown)
        self.tview.setVisible(bool(shown))
        self.empty.setVisible(not shown)
        self.card.setVisible(bool(shown))
        self.empty.setText(EMPTY[self._scope])
        self._reselect_track()
        for b in (self.b_every, self.b_all):
            b.setVisible(self._scope == "files" and bool(shown))
            b.setEnabled(not self._running)
        good = len(self._approvable())
        self.b_every.setText(f"Approve all {good}" if good > 1 else "Approve all")
        self.b_every.setEnabled(good > 0 and not self._running)
        bad = len(shown) - good if self._scope == "files" else 0
        self.blocked.setVisible(bad > 0)
        self.blocked.setText(f"{bad} can't be added")
        self.blocked.setToolTip("Stopped by the virus scan, or the file is gone")
        self.load_candidates()

    def show_track(self, track_id: int):
        self.track_id = None
        self.playlist_id = None
        self.tview.clearSelection()
        self.refresh()
        r = next((r for r in track_rows(self.svc.db, self.svc.settings.min_match_score) if r["id"] == track_id), None)
        if r is None:
            return
        r["file"] = next((f for f in self.svc.pending_files() if f["track_id"] == track_id), None)
        self.set_scope(self._scope_of(r) or "all")
        self.tview.clearSelection()
        self.track_id = track_id
        self.refresh()

    def _reselect_track(self):
        """Stay on the same track; if it has left the list, go on with the one that took its place."""
        sel = selected_rows(self.tview, self.tproxy)
        if any(r["id"] == self.track_id for r in sel):
            self._row = self._proxy_row(self.track_id)
            return
        row = self._proxy_row(self.track_id)
        if row < 0:
            row = min(self._row, self.tproxy.rowCount() - 1)
        if row < 0:
            self.track_id = None
            return
        self.tview.blockSignals(True)
        self.tview.selectRow(row)
        self.tview.blockSignals(False)
        self.tview.scrollTo(self.tproxy.index(row, 0))
        self._row = row
        self.track_id = self.tmodel.rows[self.tproxy.mapToSource(self.tproxy.index(row, 0)).row()]["id"]

    def _proxy_row(self, track_id) -> int:
        for i, r in enumerate(self.tmodel.rows):
            if r["id"] == track_id:
                return self.tproxy.mapFromSource(self.tmodel.index(i, 0)).row()
        return -1

    def _track_changed(self, *_):
        rows = selected_rows(self.tview, self.tproxy)
        if not rows:
            return
        cur = self.tview.currentIndex()
        at = self.tmodel.rows[self.tproxy.mapToSource(cur).row()] if cur.isValid() else None
        r = at if at in rows else rows[0]
        if r["id"] != self.track_id:
            self.track_id = r["id"]
            self._row = self._proxy_row(r["id"])
            self.load_candidates()
        self._update_buttons()

    def load_candidates(self):
        t = None if self.track_id is None else self.svc.db.one("SELECT * FROM tracks WHERE id=?", (self.track_id,))
        if t is None:
            self.track_id = self._shown_track = None
            self.cmodel.set_rows([])
            self.header.setText("Select a song")
            self.verdict.setText("")
            self._cand_changed()
            return
        rows = [dict(r) for r in self.svc.candidates_for(self.track_id, self.show_hidden.isChecked())]
        hidden = (self.svc.db.scalar("SELECT COUNT(*) FROM candidates WHERE track_id=?", (self.track_id,)) or 0) - len(rows)
        searches = self.svc.db.q("SELECT * FROM searches WHERE track_id=? ORDER BY id", (self.track_id,))
        srch = ", ".join(f"“{html.escape(s['query'])}” {s['status']} ({s['result_count']})" for s in searches) or "not searched"
        facts = [t["album"], fmt_dur((t["duration_ms"] or 0) / 1000), f"{t['tempo']:.0f} BPM" if t["tempo"] else "",
                 t["label"], f"genre: {t['genre_folder'] or 'Unsorted'}"]
        self.header.setText(
            f"<span style='font-size:20px;font-weight:700'>{html.escape(t['title'])}</span><br>"
            f"<span style='font-size:14px'>{html.escape(t['artists'].replace(';', ', '))}</span><br>"
            f"<span style='color:{theme.MUTED}'>" + html.escape(" · ".join(x for x in facts if x)) + "</span>")
        self._searched = f"Searches: {srch}" + (f". {hidden} weak or identical copies hidden" if hidden > 0 else "")
        fresh = self.track_id != self._shown_track
        if fresh:  # another track: best match first again
            self._shown_track = self.track_id
            self.cview.clearSelection()
            self.cview.sortByColumn(-1, Qt.AscendingOrder)
        set_rows_keep(self.cview, self.cproxy, rows)
        if rows and not self.cview.selectionModel().hasSelection():
            f = self._file_of(self.track_id)
            i = next((i for i, r in enumerate(rows) if f and r["id"] == f["cid"]), 0)
            self.cview.blockSignals(True)
            self.cview.selectRow(self.cproxy.mapFromSource(self.cmodel.index(i, 0)).row())
            self.cview.blockSignals(False)
        self._cand_changed()

    def _file_of(self, track_id):
        return next((r["file"] for r in self.tmodel.rows if r["id"] == track_id), None)

    def _cand(self):
        rows = selected_rows(self.cview, self.cproxy)
        return rows[0] if rows else None

    def _set_detail(self, text: str):
        if text != self._detail_html:  # keep the scroll position while nothing changes
            self._detail_html = text
            self.detail.setHtml(text)

    def _cand_changed(self, *_):
        self._update_buttons()
        c = self._cand()
        if self.track_id is not None:
            color, head, notes = self._judge(c)
            self.verdict.setText(f"<p style='margin:0'><span style='color:{color}'>●</span> <b>{html.escape(head)}</b></p>"
                                 + "".join(f"<p style='margin:4px 0 0 0; color:{theme.MUTED}'>{html.escape(x)}</p>"
                                           for x in notes))
        if not c:
            self._set_detail(f"<span style='color:{theme.MUTED}'>Select a copy to see how well it matches.</span>")
            return
        d = loads(c["score_detail"], {}) or {}
        flags = loads(c["flags"], []) or []
        lines = [f"<b>Match {c['score']} of 100</b>: artist {d.get('artist', '?')}, title {d.get('title', '?')}, "
                 f"duration {d.get('duration', '?')}, version penalty −{d.get('version_penalty', 0)}"
                 + (", album ✓" if d.get("album") else "") + (f", ISRC {d['isrc']}" if d.get("isrc") else "")]
        lines.append(f"<span style='color:{theme.MUTED}'>{html.escape(c['path'])}</span>")
        lf = self.svc.local_file_for_candidate(c["id"])
        if lf:
            verdict = lf["verdict"] or "ok"
            col = {"ok": theme.OK, "warn": theme.WARN, "bad": theme.BAD}[verdict]
            lines.append(
                f"<br><b>Quality check</b> <span style='color:{col}'>● "
                f"{ {'ok': 'passed', 'warn': 'warnings', 'bad': 'poor'}[verdict]}</span>: "
                f"{lf['codec']}, {lf['bitrate'] or '?'} kbps avg, {lf['sample_rate'] or '?'} Hz"
                f"{', ' + str(lf['bit_depth']) + '-bit' if lf['bit_depth'] else ''}, {lf['channels']} ch, "
                f"{fmt_dur(lf['duration_s'])}, sound up to {(lf['cutoff_hz'] or 0) / 1000:.1f} kHz. "
                f"Tags: {html.escape(lf['tag_artist'] or '—')} / {html.escape(lf['tag_title'] or '—')}")
            for f in loads(lf["flags"], []) or []:
                lines.append(f"<span style='color:{col}'>• {html.escape(f)}</span>")
            av = loads(lf["av_detail"], {}) or {}
            avs = lf["av_status"] or "unscanned"
            avc = theme.OK if avs == "clean" else theme.BAD if avs in ("infected", "suspicious") else theme.WARN
            lines.append(f"<b>Virus scan</b> <span style='color:{avc}'>● {avs}</span>"
                         + (f" ({html.escape(av.get('engine') or '')})" if av.get("engine") else ""))
            for x in (av.get("threats") or []) + (av.get("notes") or []):
                lines.append(f"<span style='color:{avc}'>• {html.escape(x)}</span>")
            if avs != "clean":
                lines.append(f"<span style='color:{theme.BAD}'>This file cannot be added until it scans clean.</span>")
        elif c["source"] == "soulseek":
            lines.append(f"Reported by sharer: {_quality(c)}, {_kbps(c) or '?'} kbps"
                         f"{' (estimated from size)' if not c['bitrate'] else ''}, "
                         f"{fmt_dur(c['duration_s']) or 'no length'}, {fmt_size(c['size'])}. "
                         "<i>Not verified until it is downloaded and checked.</i>")
        for f in flags:
            lines.append(f"<span style='color:{theme.WARN}'>⚠ {html.escape(f)}</span>")
        lines.append(f"<span style='color:{theme.MUTED}'>{self._searched}</span>")
        auth = self.svc.authorization_for(c["id"])
        if auth:
            lines.append(f"<span style='color:{theme.INFO}'>Permission: {html.escape(auth['basis'])}"
                         f"{' — ' + html.escape(auth['note']) if auth['note'] else ''} ({auth['created_at']} UTC)</span>")
        self._set_detail("<br>".join(lines))

    def _judge(self, c) -> tuple[str, str, list[str]]:
        """(colour, verdict, reasons) in plain words, for the copy that is selected."""
        if c is None:
            r = next((r for r in self.tmodel.rows if r["id"] == self.track_id), None)
            if r and status_key(r) in ("new", "searching"):
                return theme.INFO, plain_status(r), []
            return theme.WARN, "No copy found", ["Search again with other words, or try later: other people are online then."]
        facts = ", ".join(x for x in (_quality(c), f"{_kbps(c)} kbps" if _kbps(c) and (c["ext"] or "") == "mp3" else "",
                                      fmt_dur(c["duration_s"])) if x)
        flags = list(dict.fromkeys(loads(c["flags"], []) or []))
        weak = (c["score"] or 0) < 85
        flags = [x[:1].upper() + x[1:] for x in flags]
        if weak:
            flags.append(f"Matches the song you asked for {c['score'] or 0} out of 100")
        lf = self.svc.local_file_for_candidate(c["id"])
        if not (c["local_path"] and Path(c["local_path"]).exists()):
            if c["state"] in ("queued_download", "downloading"):
                return theme.INFO, "On its way", [facts]
            if weak:
                return theme.WARN, "This copy may be another song or version", flags or [facts]
            return theme.OK, "This copy looks right", [f"{facts}. Not downloaded yet."] + flags
        if lf is None:
            return theme.MUTED, "Not checked yet", ["The quality and virus check starts by itself."]
        if lf["av_status"] in ("infected", "suspicious"):
            return theme.BAD, "Blocked by the virus scan", ["This file can't be added. Reject it and try another copy."]
        notes = list(dict.fromkeys([x[:1].upper() + x[1:] for x in loads(lf["flags"], []) or []] + flags))
        safe = "no virus found" if lf["av_status"] == "clean" else "not virus-scanned yet, that happens when you approve"
        if lf["verdict"] == "bad":
            return theme.BAD, "Poor quality", notes + [f"{facts}, {safe}."]
        if weak:
            return theme.WARN, "This may be another song or version", notes + [f"{facts}, {safe}."]
        if lf["verdict"] == "warn" or notes:
            return theme.WARN, "Right song, but listen first", notes + [f"{facts}, {safe}."]
        return theme.OK, "Looks right", [f"{facts}, matches the song you asked for, {safe}."]

    def _targets(self) -> list[int]:
        """The files Approve and Reject act on: the waiting file of every selected track, or for a single track
        the copy selected on the right."""
        rows = selected_rows(self.tview, self.tproxy)
        if len(rows) > 1:
            return [r["file"]["cid"] for r in rows if r["file"]]
        c = self._cand()
        return [c["id"]] if c and c["local_path"] and Path(c["local_path"]).exists() else []

    def _update_buttons(self):
        c = self._cand()
        files = self._targets()
        n = len(files)
        many = len(selected_rows(self.tview, self.tproxy)) > 1
        self.b_approve.setText(f"Approve {n} files" if n > 1 else "Approve")
        self.b_reject.setText(f"Reject {n} files" if n > 1 else "Reject")
        self.b_approve.setVisible(bool(files))
        self.b_dl.setVisible(not files)
        state = c["state"] if c else ""
        self.b_dl.setText("See in Downloads" if state in ("queued_download", "downloading") else
                          "Download again…" if state == "downloaded" else "Download this copy…")
        self.b_dl.setEnabled(not many and c is not None and c["source"] == "soulseek")
        self.b_reject.setEnabled(bool(files) if many else c is not None)
        self.b_play.setVisible(bool(files))
        self.b_play.setEnabled(not many)
        self.b_original.setEnabled(not many and self.track_id is not None)
        self.b_research.setEnabled(self.track_id is not None)
        self._player_changed()

    # ------------------------------------------------------------ approve, reject, undo
    def _main_action(self):
        if self._targets():
            self.approve()
        elif self.b_dl.isEnabled():
            self.download()

    def approve(self):
        cids = self._targets()
        if cids:
            listening = self.listening()
            self._stop_playing()
            self._queue(cids, strict=False)
            if listening:
                self.play()

    def _approvable(self) -> list[int]:
        """The files in the list that nothing stops: a failed virus scan is final."""
        return [f["cid"] for r in self.tmodel.rows if (f := r["file"]) and f["exists"]
                and f["av_status"] not in ("infected", "suspicious")]

    @needs_fresh_av
    def approve_all(self):
        self._queue([r["file"]["cid"] for r in self.tmodel.rows if r["file"]], strict=True)

    @needs_fresh_av
    def approve_every(self):
        """Everything in the list, warnings included: the same as selecting all of it and pressing Approve."""
        cids = self._approvable()
        if cids:
            self._stop_playing()
            self._queue(cids, strict=False)

    def _queue(self, cids: list[int], **kw):
        """Approvals run one after another in the background, so the next track can be judged at once."""
        self._jobs.append((cids, kw))
        self.refresh()
        self._next_job()

    def _next_job(self):
        if self._running or not self._jobs:
            return
        self._running, self._stop = True, False
        cids, kw = self._jobs[0]

        def prog(i, n, msg):
            self.progress.setMaximum(max(n, 1))
            self.progress.setValue(i)
            if n > 1 and i < n:
                self.result.setText(f"Checking {i + 1} of {n}: {msg}")

        def finish():
            self._running = False
            self._jobs.pop(0)
            self._show_result()
            self.refresh()
            self.changed.emit()

        def done(res):
            added = res["added"]
            if added:
                warned = sum(a["warned"] for a in added)
                text = f"{added[0]['name']} added" if len(added) == 1 else f"{len(added)} added"
                if warned:
                    text += " (with warnings)" if len(added) == 1 else f", {warned} with warnings"
                self._undo.append(("approve", text, added))
            finish()
            left = [s for s in res["skipped"]]
            if left:
                extra = left[0] if len(left) == 1 else f"{len(left)} not added, still in this list"
                self.result.setText((self._undo[-1][1] + ". " if added else "") + ("Not added: " if len(left) == 1 else "")
                                    + extra)
                self.result.setToolTip("\n".join(left))
            if res["stopped"]:
                self.result.setText("Stopped. " + self.result.text())
            if res["duplicates"] and QMessageBox.question(
                    self, "Already in your library",
                    "Already in your library:\n\n" + "\n".join("• " + s.split(": already")[0] for s in left
                                                               if "already in" in s)
                    + "\n\nAdd another copy anyway?") == QMessageBox.Yes:
                self._queue(res["duplicates"], strict=False, allow_duplicate=True)
            self._next_job()

        def fail(msg):
            finish()
            QMessageBox.critical(self, "Not added", msg)
            self._next_job()

        self._show_result()
        self.workers = [run_bg(self.svc.approve_pending, cids, on_done=done, on_fail=fail, on_progress=prog,
                               cancelled=lambda: self._stop,
                               ahead=[cid for later, _ in self._jobs[1:] for cid in later], **kw)]

    def stop(self):
        self._stop = True
        self.b_stop.setEnabled(False)

    def _show_result(self):
        batch = self._running and len(self._jobs[0][0]) > 1
        self.progress.setVisible(batch)
        self.b_stop.setVisible(batch)
        self.b_stop.setEnabled(True)
        self.result.setToolTip("")
        self.b_undo.setVisible(bool(self._undo) and not self._running)
        self.result.setText("Checking…" if self._running else self._undo[-1][1] if self._undo else "")

    def reject(self):
        rows = selected_rows(self.tview, self.tproxy)
        cids = self._targets() if len(rows) > 1 else [c["id"] for c in selected_rows(self.cview, self.cproxy)]
        if not cids:
            return
        listening = self.listening()
        self._stop_playing()
        before = self.svc.reject(cids)
        if not before:
            return
        self._undo.append(("reject", "1 rejected" if len(cids) == 1 else f"{len(cids)} rejected", before))
        self.cview.clearSelection()
        self._show_result()
        self.refresh()
        if listening:
            self.play()
        self.changed.emit()

    def undo(self):
        if not self._undo or self._running:
            return
        what, _, data = self._undo.pop()
        if what == "approve":
            self.svc.undo_approve(data)
        else:
            self.svc.undo_reject(data)
        self._show_result()
        self.refresh()
        self.changed.emit()

    # ------------------------------------------------------------ other actions
    def _set_state(self, state):
        for c in selected_rows(self.cview, self.cproxy):
            self.svc.set_candidate_state(c["id"], state)
        self.refresh()
        self.changed.emit()

    def download(self):
        c = self._cand()
        if not c:
            return
        if c["state"] in ("queued_download", "downloading"):
            self.show_download.emit(c["track_id"])
        else:
            self._download(c)

    @needs_fresh_av
    def _download(self, c):
        t = self.svc.db.one("SELECT * FROM tracks WHERE id=?", (c["track_id"],))
        st = self.svc.bridge.status()
        if not st.logged_in:
            QMessageBox.warning(self, "Nicotine+ not connected", st.message)
            return
        dlg = AuthorizeDialog(c, t, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self.svc.authorize(c["id"], *dlg.answer())
        try:
            self.svc.request_download(c["id"])
        except Exception as e:
            QMessageBox.critical(self, "Download not queued", str(e))
        self.refresh()
        self.changed.emit()

    def analyze(self):
        c = self._cand()
        if not c:
            return
        self.result.setText("Checking the file…")

        def done(_):
            self._show_result()
            self.refresh()
            self.changed.emit()

        def fail(msg):
            self._show_result()
            QMessageBox.critical(self, "Check failed", msg)

        self.workers.append(run_bg(self.svc.analyze_candidate, c["id"], on_done=done, on_fail=fail))

    @needs_fresh_av
    def scan(self):
        folders = list(self.svc.settings.watch_folders) + list(self.svc.settings.existing_collection)
        folders = [f for f in folders if f and Path(f).expanduser().is_dir()]
        if not folders:
            QMessageBox.information(self, "No folders", "Add the folders to look in under Settings → Folders.")
            return
        self.scan_btn.setEnabled(False)

        def done(n):
            self.scan_btn.setEnabled(True)
            self.scan_btn.setText("Find files I already have")
            self.result.setText(f"{n} matching file{'s' if n != 1 else ''} found")
            self.refresh()
            self.changed.emit()

        def fail(msg):
            self.scan_btn.setEnabled(True)
            self.scan_btn.setText("Find files I already have")
            QMessageBox.critical(self, "Scan failed", msg)

        self.workers.append(run_bg(self.svc.scan_folders, folders, on_done=done, on_fail=fail,
                                   on_progress=lambda i, n, _: self.scan_btn.setText(f"Looking… {i} of {n}")))

    @needs_fresh_av
    def research(self):
        if self.track_id is None:
            return
        t = self.svc.db.one("SELECT * FROM tracks WHERE id=?", (self.track_id,))
        opts = self.svc.queries_for(t)
        q, ok = QInputDialog.getItem(self, "Search again", "Search words (you can change them):", opts, 0, True)
        if ok and q.strip():
            self.svc.queue_search([self.track_id], query=q.strip())
            self.changed.emit()
            self.refresh()

    # ------------------------------------------------------------ listening
    @staticmethod
    def _song_of(r) -> dict:
        return song(r["id"], r["artists"], r["title"], r["file"]["local_path"] if r["file"] else None)

    def _song(self) -> dict | None:
        """The selected song, with the copy that is selected if it is on this Mac."""
        r = next((r for r in self.tmodel.rows if r["id"] == self.track_id), None)
        if r is None:
            return None
        s, c = self._song_of(r), self._cand()
        return {**s, "path": c["local_path"] if c and self._targets() else None}

    def listening(self) -> bool:
        s = self._song()
        return s is not None and self.player.is_playing(s)

    def _queue_songs(self) -> list[dict]:
        return [self._song_of(self.tmodel.rows[self.tproxy.mapToSource(self.tproxy.index(i, 0)).row()])
                for i in range(self.tproxy.rowCount())]

    def play(self):
        """Play the selected file."""
        s = self._song()
        if s and s["path"]:
            self._heard = s
            self.player.play(s, self._queue_songs(), start=START)

    def preview_file(self):
        """Space: play or pause the selected song."""
        s = self._song()
        if s:
            self._heard = s
            self.player.toggle(s, self._queue_songs(), start=START)

    def play_original(self):
        s = self._song()
        if s:
            self._heard = s
            self.player.toggle(s, self._queue_songs(), PREVIEW)

    def _stop_playing(self):
        """Only what this page plays: another song goes on."""
        if self.listening():
            self.player.stop()

    def skip(self, seconds: float):
        if self.listening():
            self.player.skip(seconds)

    def _player_changed(self):
        s, p = self._song(), self.player
        if self.isVisible() and p.song and not same(p.song, self._heard):   # Next was pressed in the player
            self._heard = p.song
            row = self._proxy_row(p.song["track_id"])
            if row >= 0 and p.song["track_id"] != self.track_id:
                self.tview.selectRow(row)
                return
        on = s is not None and p.is_playing(s)
        for b, source, text in ((self.b_play, FILE, "Play"), (self.b_original, PREVIEW, "Official version")):
            now = on and p.source == source
            b.setText("Pause" if now else text)
            b.setIcon(icon("pause" if now else "play", theme.TEXT, 14))

    def track_menu(self, pos):
        rows = selected_rows(self.tview, self.tproxy)
        if not rows:
            return
        m = QMenu(self)
        for b, fn in ((self.b_play, self.preview_file), (self.b_approve, self.approve), (self.b_reject, self.reject),
                      (self.b_original, self.play_original), (self.b_research, self.research)):
            if not b.isHidden():
                m.addAction(b.text(), fn).setEnabled(b.isEnabled())
        if len(rows) == 1:
            m.addAction("Look it up online", lambda: open_elsewhere(self.svc, self._song_of(rows[0])))
        if len(rows) == 1 and rows[0]["file"]:
            m.addAction("Open folder", lambda: reveal_in_finder(rows[0]["file"]["local_path"]))
        m.exec(self.tview.viewport().mapToGlobal(pos))

    def menu(self, pos):
        c = self._cand()
        if not c:
            return
        m = QMenu(self)
        if c["source"] == "soulseek" and c["state"] == "new":
            m.addAction("Use this copy when I download the playlist", lambda: self._set_state("selected"))
        m.addAction("Reject", self.reject)
        if c["state"] in ("rejected", "selected"):
            m.addAction("Clear my choice", lambda: self._set_state("new"))
        if c["local_path"]:
            m.addAction("Check quality and viruses again", self.analyze)
            m.addAction("Open folder", lambda: reveal_in_finder(c["local_path"]))
        m.addSeparator()
        m.addAction("Copy path", lambda: QGuiApplication.clipboard().setText(c["path"]))
        stem = path_parts(c["path"])[1]
        m.addAction("Copy file name", lambda: QGuiApplication.clipboard().setText(stem))
        m.exec(self.cview.viewport().mapToGlobal(pos))
