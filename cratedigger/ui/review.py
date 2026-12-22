"""Review page: approve or reject the files that arrived, and choose a copy where the app could not decide."""
from __future__ import annotations

import html
import logging
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QInputDialog, QLabel,
                               QLineEdit, QMenu, QMessageBox, QProgressBar, QPushButton, QSplitter, QTextBrowser,
                               QVBoxLayout, QWidget)

from ..core.audio_analysis import FFMPEG
from ..core.db import loads
from ..core.service import AUTH_BASES
from ..core.text import path_parts
from . import theme
from .common import (Col, DictTableModel, fmt_dur, fmt_size, hbox, make_table, needs_fresh_av, open_path,
                     reveal_in_finder, run_bg, score_color, selected_rows, set_rows_keep)
from .playlist import STATUS_COLORS as TRACK_COLORS, plain_status, status_key, track_rows

log = logging.getLogger(__name__)
LISTEN_S = 90   # seconds played before it stops by itself
SKIP_S = 30     # what the arrow keys jump


def cut_clip(path: str, start: float, out: str) -> str:
    """Write the part of the song from `start` on as a plain WAV, which the Mac's own player can play at once."""
    p = subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-y", "-ss", f"{start:.1f}", "-i", path, "-t", str(LISTEN_S),
                        "-vn", "-ac", "2", "-ar", "44100", "-f", "wav", out], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(p.stderr[-300:] or "ffmpeg could not read this file")
    return out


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


STATE_COLORS = {"selected": "#C99BF2", "rejected": theme.MUTED, "authorized": theme.INFO, "queued_download": theme.INFO,
                "downloading": theme.INFO, "downloaded": theme.OK, "failed": theme.BAD}

CAND_COLS = [
    Col("Score", "score", align="right", width=46, color=lambda r: score_color(r["score"])),
    Col("Where", "source", fmt=lambda r: "Soulseek" if r["source"] == "soulseek" else "On this Mac", width=80),
    Col("Version", "version", width=120),
    Col("Quality", "quality_tier", fmt=_quality, sort=lambda r: r["quality_tier"] or 99, width=110),
    Col("kbps", "bitrate", fmt=lambda r: _kbps(r) or "", sort=lambda r: _kbps(r) or 0, align="right", width=48,
        tip=lambda r: "reported by the sharer" if r["bitrate"] else "estimated from size ÷ duration"),
    Col("Rate", "sample_rate", fmt=lambda r: (f"{r['sample_rate'] / 1000:g}k" if r["sample_rate"] else "")
        + (f"/{r['bit_depth']}" if r["bit_depth"] else ""), width=58),
    Col("Length", "duration_s", fmt=_dur, sort=lambda r: r["duration_s"] or 0, width=86, align="right"),
    Col("Size", "size", fmt=lambda r: fmt_size(r["size"]), sort=lambda r: r["size"] or 0, width=66, align="right"),
    Col("User", "username", width=100),
    Col("Slot", "free_slot", fmt=lambda r: ("free" if r["free_slot"] else "busy") if r["source"] == "soulseek" else "",
        color=lambda r: theme.OK if r["free_slot"] else theme.MUTED, width=46),
    Col("Queue", "queue_len", align="right", width=46),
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
    Col("Status", "status", width=140, color=check_color, fmt=check_text,
        tip=lambda r: "\n".join(loads((r.get("file") or {}).get("lf_flags"), []) or []) or None),
    Col("Match", "best_score", align="right", width=46, fmt=lambda r: _score(r), color=lambda r: score_color(_score(r)),
        sort=lambda r: _score(r) if _score(r) is not None else -1),
    Col("Track", "title", fmt=lambda r: f"{r['artists'].replace(';', ', ')} — {r['title']}", width=250),
    Col("Playlist", "playlists", width=120),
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


VIEWS = [("files", "Files to approve"), ("choose", "Choose a copy"), ("missing", "Not found"), ("all", "All tracks")]
EMPTY = {
    "files": "Nothing is waiting for your approval.\n\nDownloads appear here when they finish.",
    "choose": "No track needs a choice from you.",
    "missing": "Every track you searched for was found.",
    "all": "No tracks yet. Add a playlist first.",
}


class ReviewPage(QWidget):
    changed = Signal()
    show_download = Signal(int)

    def __init__(self, svc, parent=None):
        super().__init__(parent)
        self.svc = svc
        self.track_id: int | None = None
        self._shown_track: int | None = None
        self._row = 0                       # where the user was in the list: the next track moves up into this row
        self._scope = "files"
        self._jobs: list[tuple[list[int], dict]] = []   # approvals waiting for the one that is running
        self._running = False
        self._stop = False
        self._undo: list[tuple[str, str, list]] = []    # (what, text, data), latest last
        self._player: subprocess.Popen | None = None
        self._playing = ""
        self._play_from = self._play_began = 0.0    # where in the song it started, and when
        self._play_ask = 0                          # the latest request to play; older ones are dropped
        self._clips = tempfile.TemporaryDirectory(prefix="cratedigger-listen-")
        self._rescored = False
        self.workers = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 12)
        lay.setSpacing(8)
        title = QLabel("Review")
        title.setObjectName("h1")
        self.tabs = {}
        group = QButtonGroup(self)
        for key, text in VIEWS:
            b = self.tabs[key] = QPushButton(text)
            b.setCheckable(True)
            b.setAutoDefault(False)
            group.addButton(b)
            b.clicked.connect(lambda _=False, k=key: self.set_scope(k))
        self.tabs["files"].setChecked(True)
        self.scan_btn = QPushButton("Find files I already have")
        self.scan_btn.setToolTip("Look through your downloads folders and the music you already have (see Settings) for songs that match your playlists. "
                                 "Nothing there is changed; matches appear under “Files to approve”.")
        self.scan_btn.clicked.connect(lambda: self.scan())
        lay.addWidget(hbox(title, None, *self.tabs.values(), None, self.scan_btn))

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
        self.b_every.setObjectName("primary")
        self.b_every.setToolTip("Add every file in this list, also those with warnings or a weak match. Only files that "
                                "fail the virus scan or are already in your library stay out. Undo takes them all back")
        self.b_every.clicked.connect(lambda: self.approve_every())
        self.b_all = QPushButton("Approve only those that pass")
        self.b_all.setToolTip("Add every file that is virus-free, has no quality warnings and clearly matches its track "
                              "(85 or more). The rest stay here for you to decide")
        self.b_all.clicked.connect(lambda: self.approve_all())
        lay.addWidget(hbox(self.b_every, self.b_all, self.progress, self.b_stop, self.result, self.b_undo, None))

        split = self.split = QSplitter(Qt.Horizontal)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        self.tmodel = DictTableModel(LEFT_COLS)
        self.tview, self.tproxy = make_table(self.tmodel)
        self.tview.sortByColumn(-1, Qt.AscendingOrder)  # playlist order until a header is clicked
        self.tview.selectionModel().selectionChanged.connect(self._track_changed)
        self.tview.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tview.customContextMenuRequested.connect(self.track_menu)
        self.empty = QLabel()
        self.empty.setObjectName("muted")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        ll.addWidget(self.tview, 1)
        ll.addWidget(self.empty, 1)
        split.addWidget(left)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(8, 0, 0, 0)
        rl.setSpacing(6)
        self.header = QLabel("Select a track")
        self.header.setTextFormat(Qt.RichText)
        self.header.setWordWrap(True)
        rl.addWidget(self.header)

        def button(text, tip, fn, primary=False):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda: fn())
            if primary:
                b.setObjectName("primary")
            return b
        self.b_play = button("▶ Play", "Listen, starting a third into the song (Space). ← and → jump 30 seconds", self.preview_file)
        self.b_approve = button("Approve", "Add to your library, even with warnings: you decide (A or Return). "
                                "The file is virus-scanned first", self.approve, True)
        self.b_dl = button("Download this copy…", "Fetch the selected copy (Return)", self.download, True)
        self.b_reject = button("Reject", "Not this one (R or Delete)", self.reject)
        self.b_spotify = button("▶ Original", "Hear the original on Spotify", self.preview_spotify)
        self.b_research = button("Search again…", "Search Soulseek again, with other words if you like", self.research)
        self.show_hidden = QCheckBox("Show weak && identical copies")
        self.show_hidden.toggled.connect(self.load_candidates)
        rl.addWidget(hbox(self.b_play, self.b_approve, self.b_dl, self.b_reject, self.b_spotify, self.b_research,
                          None, self.show_hidden))

        self.cmodel = DictTableModel(CAND_COLS)
        self.cview, self.cproxy = make_table(self.cmodel)
        self.cview.selectionModel().selectionChanged.connect(self._cand_changed)
        self.cview.setContextMenuPolicy(Qt.CustomContextMenu)
        self.cview.customContextMenuRequested.connect(self.menu)
        csplit = QSplitter(Qt.Vertical)
        csplit.addWidget(self.cview)
        self.detail = QTextBrowser()
        self.detail.setOpenLinks(False)
        self._detail_html = ""
        csplit.addWidget(self.detail)
        csplit.setSizes([330, 230])
        rl.addWidget(csplit, 1)
        split.addWidget(right)
        split.setSizes([480, 860])
        lay.addWidget(split, 1)
        hint = QLabel("Keys: Space plays or stops, ← → jump 30 seconds, A or Return approves, R or Delete rejects, "
                      "↑ ↓ move. Decide while a song plays and the next one starts.")
        hint.setObjectName("muted")
        lay.addWidget(hint)

        for keys, fn in ((("Space",), self.preview_file), (("A",), self.approve), (("Return", "Enter"), self._main_action),
                         (("R", "Delete", "Backspace"), self.reject),
                         (("Left",), lambda: self.skip(-SKIP_S)), (("Right",), lambda: self.skip(SKIP_S))):
            for k in keys:
                QShortcut(QKeySequence(k), self, activated=lambda f=fn: f(),
                          context=Qt.WidgetWithChildrenShortcut)
        self._show_result()
        self._update_buttons()

    # ------------------------------------------------------------ loading
    def set_scope(self, scope: str):
        self._scope = scope
        self.tabs[scope].setChecked(True)
        self._row = 0
        self.tview.clearSelection()
        self.track_id = None
        self.refresh()

    @staticmethod
    def _scope_of(r) -> str:
        if r["file"]:
            return "files"
        return {"choose": "choose", "missing": "missing", "dl_failed": "choose" if r["best_score"] else "missing"}.get(
            status_key(r), "")

    def refresh(self):
        if not self._rescored:
            self._rescored = True
            try:  # scores saved by older versions could be too low (title counted twice when tags were read)
                self.svc.rescore_waiting_files()
            except Exception:
                log.exception("could not re-score the waiting files")
        files = {f["track_id"]: f for f in self.svc.pending_files()}
        busy = {cid for cids, _ in self._jobs for cid in cids}
        rows = track_rows(self.svc.db, self.svc.settings.min_match_score)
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
        self.empty.setText(EMPTY[self._scope])
        self._reselect_track()
        for b in (self.b_every, self.b_all):
            b.setVisible(self._scope == "files")
            b.setEnabled(bool(shown) and not self._running)
        self.b_every.setText(f"Approve all {len(shown)}" if len(shown) > 1 else "Approve all")
        self.load_candidates()

    def show_track(self, track_id: int):
        self.track_id = None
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
            self.header.setText("Select a track")
            self._cand_changed()
            return
        rows = [dict(r) for r in self.svc.candidates_for(self.track_id, self.show_hidden.isChecked())]
        hidden = (self.svc.db.scalar("SELECT COUNT(*) FROM candidates WHERE track_id=?", (self.track_id,)) or 0) - len(rows)
        searches = self.svc.db.q("SELECT * FROM searches WHERE track_id=? ORDER BY id", (self.track_id,))
        srch = ", ".join(f"“{html.escape(s['query'])}” {s['status']} ({s['result_count']})" for s in searches) or "not searched"
        facts = [t["album"], fmt_dur((t["duration_ms"] or 0) / 1000), f"{t['tempo']:.0f} BPM" if t["tempo"] else "",
                 t["label"], f"folder: {t['genre_folder'] or 'Unsorted'}"]
        self.header.setText(
            f"<span style='font-size:15px;font-weight:600'>{html.escape(t['artists'].replace(';', ', '))} — "
            f"{html.escape(t['title'])}</span><br><span style='color:{theme.MUTED}'>"
            + html.escape(" · ".join(x for x in facts if x)) +
            f"<br>Searches: {srch}" + (f" · {hidden} weak or identical copies hidden" if hidden > 0 else "") + "</span>")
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
        if not c:
            self._set_detail(f"<span style='color:{theme.MUTED}'>Select a copy to see how well it matches.</span>")
            return
        d = loads(c["score_detail"], {}) or {}
        flags = loads(c["flags"], []) or []
        lines = [f"<b>Match {c['score']}</b> — artist {d.get('artist', '?')}, title {d.get('title', '?')}, "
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
        auth = self.svc.authorization_for(c["id"])
        if auth:
            lines.append(f"<span style='color:{theme.INFO}'>Permission: {html.escape(auth['basis'])}"
                         f"{' — ' + html.escape(auth['note']) if auth['note'] else ''} ({auth['created_at']} UTC)</span>")
        self._set_detail("<br>".join(lines))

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
        self.b_play.setEnabled(not many and bool(files))
        self.b_research.setEnabled(self.track_id is not None)
        self.b_spotify.setEnabled(self.track_id is not None)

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

    @needs_fresh_av
    def approve_all(self):
        self._queue([r["file"]["cid"] for r in self.tmodel.rows if r["file"]], strict=True)

    @needs_fresh_av
    def approve_every(self):
        """Everything in the list, warnings included: the same as selecting all of it and pressing Approve."""
        cids = [r["file"]["cid"] for r in self.tmodel.rows if r["file"]]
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

    def preview_spotify(self):
        from ..core.review import spotify_url
        t = self.svc.db.one("SELECT spotify_uri FROM tracks WHERE id=?", (self.track_id,))
        if t and t["spotify_uri"]:
            # Opens the Spotify app if installed, otherwise the web player
            subprocess.Popen(["open", t["spotify_uri"]]) if Path("/Applications/Spotify.app").exists() \
                else open_path(spotify_url(t["spotify_uri"]))

    def _stop_playing(self):
        """Close the player this page opened."""
        self._play_ask += 1
        self.b_play.setText("▶ Play")
        self._playing = ""
        if self._player is not None and self._player.poll() is None:
            self._player.terminate()
            self._player.wait(2)
        self._player = None

    def listening(self) -> bool:
        return bool(self._playing) and (self._player is None or self._player.poll() is None)

    def preview_file(self):
        """Space: play the selected file, or stop if it is the one playing."""
        path = self._play_path()
        if self.listening() and self._playing == path:
            self._stop_playing()
        elif path:
            self.play()

    def _play_path(self) -> str:
        c = self._cand()
        return c["local_path"] if c and self._targets() else ""

    def play(self, start: float | None = None):
        """Play the selected file without opening a window, from a third in unless told where."""
        self._stop_playing()
        path, c = self._play_path(), self._cand()
        if not path:
            return
        if start is None:
            lf = self.svc.local_file_for_candidate(c["id"])
            start = ((lf["duration_s"] if lf else None) or c["duration_s"] or 0) / 3
        self._playing, self._play_from, self._play_began = path, start, time.monotonic()
        self.b_play.setText("■ Stop")
        ask = self._play_ask
        clip = str(Path(self._clips.name) / f"{ask}.wav")

        def ready(_):
            if ask != self._play_ask:   # stopped or moved on meanwhile
                Path(clip).unlink(missing_ok=True)
                return
            self._launch([shutil.which("afplay") or "/usr/bin/afplay", clip])
            self._play_began = time.monotonic()
            self._watch(ask, clip)

        def fail(msg):
            log.warning("no clip of %s: %s", path, msg)
            if ask == self._play_ask:   # let macOS try with its own preview window
                self._launch(["qlmanage", "-p", path])
                self._watch(ask, clip)
        run_bg(cut_clip, path, start, clip, on_done=ready, on_fail=fail)

    def _launch(self, args: list[str]):
        try:
            self._player = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log.warning("cannot play: %s", e)
            self._stop_playing()

    def _watch(self, ask: int, clip: str):
        """Put the button back when the player ends by itself, and throw the clip away."""
        if ask == self._play_ask and self.listening():
            QTimer.singleShot(300, self, lambda: self._watch(ask, clip))
            return
        Path(clip).unlink(missing_ok=True)
        if ask == self._play_ask:
            self._stop_playing()

    def skip(self, seconds: float):
        if self.listening() and self._playing == self._play_path():
            self.play(max(0.0, self._play_from + time.monotonic() - self._play_began + seconds))

    def hideEvent(self, e):
        self._stop_playing()
        super().hideEvent(e)

    def track_menu(self, pos):
        rows = selected_rows(self.tview, self.tproxy)
        if not rows:
            return
        m = QMenu(self)
        for b, fn in ((self.b_play, self.preview_file), (self.b_approve, self.approve), (self.b_reject, self.reject),
                      (self.b_research, self.research)):
            if not b.isHidden():
                m.addAction(b.text(), fn).setEnabled(b.isEnabled())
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
