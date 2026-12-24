"""Send playlists to rekordbox: choose them, see what would be added, send, and take it back if it was a mistake."""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QGridLayout, QLabel, QMessageBox, QProgressBar, QScrollArea,
                               QStackedWidget, QVBoxLayout, QWidget)

from ..core import rekordbox, rekordbox_direct as rd
from . import theme
from .common import ElidedLabel, button, hbox, reveal_in_finder, run_bg

log = logging.getLogger(__name__)
XML_TIP = ("Writes a file that rekordbox can show under “rekordbox xml”. You then import the playlists there by hand. "
           "Works with any version of rekordbox")


def songs(n: int) -> str:
    return f"{n} song{'s' if n != 1 else ''}"


def _label(text="", kind="", wrap=True) -> QLabel:
    w = QLabel(text)
    w.setObjectName(kind)
    w.setWordWrap(wrap)
    return w


class _Row:
    """One playlist: tick it, choose where it goes, and see what that would add."""

    def __init__(self, dlg: SendDialog, pid: int, name: str, ready: int):
        self.dlg, self.pid, self.name, self.plan = dlg, pid, name, None
        self.picked = False             # the user chose where it goes
        self.tick = QCheckBox()
        self.tick.setAccessibleName(f"Send {name}")
        self.label = ElidedLabel(name)
        self.label.setMinimumWidth(170)
        self.target = QComboBox()
        self.target.setMaxVisibleItems(18)
        self.target.setFixedWidth(260)
        self.target.setAccessibleName(f"Rekordbox playlist for {name}")
        self.info = _label("", "muted")
        self.info.setMinimumWidth(230)
        self.ready = ready
        self.tick.setEnabled(ready > 0)

    def fill(self, snap: rd.Snapshot, remembered: str | None) -> None:
        chosen = self.target.currentData() if self.target.count() else None
        want = snap.target(chosen)
        if want is None and not (self.picked and chosen is None):
            want = snap.target(remembered) or snap.target_named(self.name)
        self.target.blockSignals(True)
        self.target.clear()
        self.target.addItem("New playlist with this name", None)
        for t in snap.targets:
            self.target.addItem(t.label, t.id)
        self.target.setCurrentIndex(max(0, self.target.findData(want.id)) if want else 0)
        self.target.blockSignals(False)

    def update(self) -> None:
        on = self.tick.isChecked()
        self.target.setEnabled(on)
        self.plan = None
        self.info.setToolTip("")
        if not self.ready:
            self.info.setText("Nothing in your library yet")
        elif not on:
            self.info.setText(f"{songs(self.ready)} in your library")
        else:
            p = self.plan = rd.plan(self.dlg.svc.db, self.dlg.snap, self.pid, self.target.currentData())
            text = [f"<span style='color:{theme.TEXT}'>{p.adds(self.dlg.use_similar.isChecked())} to add</span>"]
            if n := p.count("there"):
                text.append(f"{n} already there")
            if p.not_in_library:
                text.append(f"{p.not_in_library} not in your library yet")
            if p.target_id is None and (n := len(self.dlg.snap.named(self.name))):
                text.append(f"<span style='color:{theme.WARN}'>rekordbox already has " + (
                    "a playlist with this name, this makes a second one" if n == 1 else
                    f"{n} playlists with this name, choose one on the left or this makes another") + "</span>")
            out = [i for i in p.items if i.state in ("removed", "gone")]
            if gone := sum(i.state == "gone" for i in out):
                text.append(f"<span style='color:{theme.WARN}'>{gone} left out, file missing</span>")
            if removed := len(out) - gone:
                text.append(f"<span style='color:{theme.WARN}'>{removed} left out, you deleted "
                            f"{'it' if removed == 1 else 'them'} in rekordbox before</span>")
            self.info.setText(", ".join(text))
            self.info.setToolTip("\n".join(["Left out:"] + [i.name for i in out]) if out else "")


class SendDialog(QDialog):
    def __init__(self, svc, playlist_id: int | None = None, parent=None):
        super().__init__(parent)
        self.svc, self.first = svc, playlist_id
        self.snap = rd.Snapshot()
        self.backup = None              # of the send that just finished
        self.sent = False               # something in rekordbox changed
        self._writing = False
        self._after_quit = None         # what goes on once rekordbox is closed
        self._retry = self.start        # what Try again does
        self.setWindowTitle("Send to rekordbox")
        self.resize(820, 520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(12)
        self.title = _label("Send to rekordbox", "h1")
        lay.addWidget(self.title)
        self.pages = QStackedWidget()
        lay.addWidget(self.pages, 1)
        self._build_busy()
        self._build_choose()
        self._build_wait()
        self._build_message()
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self._look_again)
        self.start()

    # ------------------------------------------------------------ the four views
    def _page(self) -> QVBoxLayout:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)
        self.pages.addWidget(w)
        return lay

    def _build_busy(self):
        lay = self._page()
        self.busy = _label("", "muted")
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        lay.addStretch(1)
        lay.addWidget(self.busy, 0, Qt.AlignHCenter)
        lay.addWidget(self.bar)
        lay.addStretch(1)

    def _build_choose(self):
        lay = self._page()
        self.note = _label()
        self.note.setStyleSheet(f"color: {theme.WARN};")
        lay.addWidget(_label("Tick the playlists to send and choose where each one goes. Songs are only added: nothing that "
                             "is in rekordbox now is changed or removed.", "muted"))
        lay.addWidget(self.note)
        body = QWidget()
        self.grid = QGridLayout(body)
        self.grid.setContentsMargins(0, 0, 8, 0)
        self.grid.setHorizontalSpacing(12)
        self.grid.setVerticalSpacing(10)
        self.grid.setColumnStretch(1, 2)
        self.grid.setColumnStretch(3, 3)
        for c, text in ((1, "Your playlist"), (2, "Goes into, in rekordbox"), (3, "What happens")):
            self.grid.addWidget(_label(text, "section"), 0, c)
        rows = self.svc.db.q("SELECT p.id, p.name, COUNT(DISTINCT l.track_id) FROM playlists p JOIN playlist_tracks pt ON "
                             "pt.playlist_id=p.id LEFT JOIN library l ON l.track_id=pt.track_id GROUP BY p.id "
                             "ORDER BY p.id=? DESC, p.id DESC", (self.first or 0,))
        self.rows = [_Row(self, *r) for r in rows]
        for n, r in enumerate(self.rows, 1):
            for c, w in enumerate((r.tick, r.label, r.target, r.info)):
                self.grid.addWidget(w, n, c)
            r.tick.setChecked(r.ready > 0 and (r.pid == self.first or len(self.rows) == 1))
            r.tick.toggled.connect(lambda _, r=r: self._changed(r))
            r.target.currentIndexChanged.connect(lambda _, r=r: self._changed(r, picked=True))
        self.grid.setRowStretch(len(self.rows) + 1, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(body)
        lay.addWidget(scroll, 1)
        self.use_similar = QCheckBox()
        self.use_similar.setChecked(True)
        self.use_similar.setToolTip("The same artist, title and length. Rekordbox's own copy keeps its cue points and beat "
                                    "grid. Untick this to add your new file next to it")
        self.use_similar.toggled.connect(self._count)
        lay.addWidget(self.use_similar)
        self.b_send = button("Send", self.send, kind="primary")
        self.b_send.setDefault(True)
        self.b_back = button("Undo the last send", self.undo, "Put the rekordbox library back as it was before", "ghost")
        self.b_xml = button("Use the rekordbox xml file instead", self.by_xml, XML_TIP, "ghost")
        lay.addWidget(hbox(self.b_xml, self.b_back, None, button("Cancel", self.reject), self.b_send))

    def _build_wait(self):
        lay = self._page()
        self.wait_text = _label("Quit rekordbox to go on", "h2")
        self.wait_text.setAlignment(Qt.AlignCenter)
        lay.addStretch(1)
        lay.addWidget(self.wait_text)
        why = _label("Rekordbox keeps its library to itself while it is open. Save what you are doing and quit it (⌘Q in "
                     "rekordbox). This goes on by itself as soon as it is closed.", "muted")
        why.setAlignment(Qt.AlignCenter)
        lay.addWidget(why)
        lay.addStretch(1)
        lay.addWidget(hbox(None, button("Cancel", self._stop_waiting)))

    def _build_message(self):
        lay = self._page()
        self.head, self.text = _label("", "h2"), _label("", "")
        self.text.setTextFormat(Qt.PlainText)
        self.text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.head)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.text.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        scroll.setWidget(self.text)
        lay.addWidget(scroll, 1)
        self.b_xml2 = button("Use the rekordbox xml file instead", self.by_xml, XML_TIP)
        self.b_undo = button("Undo this send", self.undo, "Put the rekordbox library back as it was before")
        self.b_fix = button("Put the library back", self.recover, kind="primary")
        self.b_again = button("Try again", lambda: self._retry())
        self.b_done = button("Done", self.accept, kind="primary")
        lay.addWidget(hbox(self.b_undo, self.b_xml2, None, self.b_again, self.b_fix, self.b_done))

    # ------------------------------------------------------------ moving between them
    def _show_busy(self, text: str) -> None:
        self.busy.setText(text)
        self.pages.setCurrentIndex(0)

    def _message(self, head: str, text: str, *, undo=False, xml=False, fix=False, again=False) -> None:
        self._retry = self.start
        self.head.setText(head)
        self.text.setText(text)
        for b, on in ((self.b_undo, undo), (self.b_xml2, xml), (self.b_fix, fix), (self.b_again, again)):
            b.setVisible(on)
        self.b_done.setText("Close" if fix or again or xml else "Done")
        self.pages.setCurrentIndex(3)

    def _work(self, text: str, fn, *args, done, writing=False, **kw) -> None:
        """Run fn in the background. Errors come back as objects: what to offer depends on which one it is."""
        self._show_busy(text)
        self._writing = writing

        def go():
            try:
                return fn(*args, **kw)
            except rd.RekordboxError as e:
                return e

        def back(res):
            self._writing = False
            if isinstance(res, rd.RekordboxOpen):
                def again():
                    self._work(text, fn, *args, done=done, writing=writing, **kw)
                if str(res) == "Rekordbox is open.":
                    self._wait_then(again)
                else:
                    self._message("The rekordbox library is in use", f"{res}\n\nQuit that app and try again. If it is a helper "
                                  "of rekordbox itself, wait a moment, or restart the Mac if it stays. Nothing was changed.",
                                  again=True)
                    self._retry = again
            elif isinstance(res, rd.Changed):
                self.start(str(res))
            elif isinstance(res, rd.Unfinished):
                self.start()
            elif isinstance(res, rd.Unsure):
                self._ask_sure()
            elif isinstance(res, rd.RekordboxError):
                self._message("That did not work", str(res), xml=isinstance(res, rd.Unsupported), again=True)
            else:
                done(res)

        def fail(msg):
            self._writing = False
            self._message("That did not work", msg, xml=True, again=True)
        self._worker = run_bg(go, on_done=back, on_fail=fail)

    def start(self, note: str = "") -> None:
        """Read the rekordbox library, which may be open for that."""
        if rd.unfinished():
            self._message("The last send was cut off halfway", "CrateDigger stopped while it was writing to your rekordbox "
                          "library, for example because the Mac switched off. Put the library back as it was before that "
                          "send, then send again. Don't open rekordbox before you do.", fix=True)
            return

        def read():
            rd.prepare()
            return rd.read(), rd.last_send()

        def done(res):
            self.snap, self.backup = res
            self.note.setText(note)
            self.note.setVisible(bool(note))
            self.b_back.setVisible(self.backup is not None)
            for r in self.rows:
                r.fill(self.snap, self.svc.db.scalar("SELECT rb_playlist_id FROM rekordbox_targets WHERE playlist_id=?",
                                                     (r.pid,)))
                r.update()
            self._count()
            self.pages.setCurrentIndex(1)
        self._work("Reading your rekordbox library…" if rd.ready() else "Setting up the rekordbox connection, one time only…",
                   read, done=done)

    def _changed(self, row: _Row, picked: bool = False) -> None:
        row.picked |= picked
        row.update()
        self._count()

    def _count(self, *_) -> None:
        plans = [r.plan for r in self.rows if r.plan]
        similar = sum(p.count("similar") for p in plans)
        self.use_similar.setVisible(similar > 0)
        self.use_similar.setText(f"Rekordbox already has {similar} of these songs in another file. Use "
                                 f"{'that one' if similar == 1 else 'those'}, with the cue points")
        if self.sender() is self.use_similar:
            for r in self.rows:
                r.update()
            plans = [r.plan for r in self.rows if r.plan]
        n = sum(p.adds(self.use_similar.isChecked()) for p in plans)
        there = plans and all(p.count("there") for p in plans)
        self.b_send.setText(f"Send {songs(n)}" if n else "All there already, done" if there else "Nothing to send")
        self.b_send.setEnabled(n > 0 or bool(there))

    # ------------------------------------------------------------ sending
    def send(self) -> None:
        rows = [r for r in self.rows if r.plan and r.plan.adds(self.use_similar.isChecked())]
        if rows:
            similar = self.use_similar.isChecked()
            self._work("Sending to rekordbox…", rd.send, self.svc.db, [(r.pid, r.target.currentData()) for r in rows],
                       use_similar=similar, expected=[r.plan.adds(similar) for r in rows], done=self._sent, writing=True)
        else:
            self._note_there(self.rows)
            self.accept()

    def _sent(self, res: dict) -> None:
        self.sent, self.backup = True, res["backup"]
        lines = [f"{p['name']}: {songs(p['added'])} added" + (f", {p['already']} already there" if p["already"] else "")
                 for p in res["playlists"]]
        if res["new_songs"]:
            lines += ["", f"{songs(res['new_songs'])} {'is' if res['new_songs'] == 1 else 'are'} new to rekordbox and "
                      f"{'has' if res['new_songs'] == 1 else 'have'} no waveform, BPM or beat grid yet. In rekordbox, open the "
                      "playlist, select the songs, right-click and choose Analyze Track."]
        if res["left_out"]:
            lines += ["", "Left out:", *res["left_out"]]
        if res["notes"]:
            lines += ["", "Good to know:", *res["notes"]]
        self._message(f"{songs(res['songs'])} sent. You can open rekordbox now.", "\n".join(lines), undo=True)

    def undo(self) -> None:
        if self.pages.currentIndex() == 1 and QMessageBox.question(
                self, "Undo the last send", "Put your rekordbox library back as it was before the last send?") != QMessageBox.Yes:
            return

        def done(_):
            self.sent = True
            self._message("Taken back", "Your rekordbox library is as it was before that send.")
        self._work("Putting the library back…", rd.undo, self.svc.db, self.backup, done=done, writing=True)

    def recover(self, sure: bool = False) -> None:
        self._work("Putting the library back…", rd.recover, rd.unfinished(), sure=sure, done=lambda _: self.start(),
                   writing=True)

    def _ask_sure(self) -> None:
        box = QMessageBox(QMessageBox.Question, "Rekordbox library", "Did you use rekordbox after CrateDigger stopped?",
                          QMessageBox.Cancel, self)
        box.setInformativeText("If you did, putting the library back would lose what you changed there. It is then left as "
                               "it is, and the playlist of that send may be incomplete.")
        no = box.addButton("No, put it back", QMessageBox.AcceptRole)
        yes = box.addButton("Yes, leave it as it is", QMessageBox.ActionRole)
        box.exec()
        if box.clickedButton() is no:
            self.recover(sure=True)
        else:
            if box.clickedButton() is yes:
                rd.keep(rd.unfinished())
            self.start()

    def _wait_then(self, go_on) -> None:
        self._after_quit = go_on
        self.pages.setCurrentIndex(2)
        self.timer.start()

    def _look_again(self) -> None:
        try:
            if rd.is_open():
                return
        except rd.RekordboxError:
            return
        self.timer.stop()
        go_on, self._after_quit = self._after_quit, None
        if go_on:
            go_on()

    def _stop_waiting(self) -> None:
        self.timer.stop()
        self._after_quit = None
        self.start()

    def by_xml(self) -> None:
        self.accept()
        send_by_xml(self.parentWidget(), self.svc)

    def reject(self) -> None:
        if not self._writing:           # a send that runs is finished first
            self.timer.stop()
            self._after_quit = None
            self._note_there([r for r in self.rows if not r.picked])    # another target may only have been looked at
            super().reject()

    def _note_there(self, rows: list[_Row]) -> None:
        """What is all in rekordbox already needs no sending any more."""
        for r in rows:
            if r.plan and rd.note_there(self.svc.db, r.plan):
                self.sent = True


def open_send(parent, svc, playlist_id: int | None = None) -> bool:
    """Returns whether anything was sent or taken back."""
    if not svc.db.scalar("SELECT COUNT(*) FROM library"):
        QMessageBox.information(parent, "Nothing to send yet", "Your library is empty. Approve songs on the Review page first.")
        return False
    dlg = SendDialog(svc, playlist_id, parent)
    dlg.exec()
    return dlg.sent


def send_by_xml(parent, svc) -> None:
    """The other way: one xml file for rekordbox. Its steps are explained the first time only."""
    first = not rekordbox.exported_before(svc.settings)
    try:
        res = svc.export_rekordbox()
    except Exception as e:
        QMessageBox.critical(parent, "Export failed", str(e))
        return
    where = ", ".join(["rekordbox xml", *svc.settings.rekordbox_folder_path])
    msg = f"{res['tracks']} songs in {res['playlists']} playlists are ready for rekordbox, under {where}.\n\n"
    steps = ("One-time setup in rekordbox:\n"
             "1. In Preferences, View, Layout: tick “rekordbox xml”.\n"
             "2. In Preferences, Advanced, Database, rekordbox xml, Imported Library: choose the file that opens in "
             "Finder now.\n\n")
    msg += steps if first else ""
    msg += ("In rekordbox, click the refresh arrow next to “rekordbox xml”, then right-click a playlist and choose Import "
            "Playlist. CrateDigger keeps this file up to date from now on.")
    if res["missing_files"]:
        msg += f"\n\n{res['missing_files']} songs were left out because their file is missing."
    box = QMessageBox(QMessageBox.Information, "Rekordbox xml file", msg, QMessageBox.Ok, parent)
    show = None if first else box.addButton("Show setup steps", QMessageBox.HelpRole)
    box.exec()
    if show is not None and box.clickedButton() is show:
        QMessageBox.information(parent, "Rekordbox setup", steps.strip() + "\n\nThe file is:\n" + res["xml"])
        first = True
    if first:
        reveal_in_finder(res["xml"])
