"""The real window, off-screen, on made-up data."""
import os
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from PySide6 import QtCore, QtTest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402

from cratedigger.core import playback, previews  # noqa: E402
from cratedigger.core.bridge import NicotineBridge  # noqa: E402
from cratedigger.core.config import Settings  # noqa: E402
from cratedigger.core.db import Database  # noqa: E402
from cratedigger.core.service import Service  # noqa: E402


class FakeEngine:
    """Remembers what was asked of it."""
    def __init__(self):
        self.volume, self.duration, self.position, self.path, self.playing, self.ended = 1.0, 0.0, 0.0, "", False, False
        self.log = []

    def prepare(self, progress=None):
        pass

    def play(self, path, start=0.0, duration=None):
        self.path, self.position, self.duration, self.playing = str(path), start, 300.0, True
        self.log.append((os.path.basename(path), round(start)))

    def seek(self, s):
        self.position = s
        self.log.append(("seek", round(s)))

    def pause(self):
        self.playing = False

    stop = pause

    def resume(self):
        self.playing = True

    def tick(self):
        pass


@pytest.fixture(scope="session")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def until(app, ok):
    for _ in range(600):
        if ok():
            return
        app.processEvents()
        QtCore.QThread.msleep(5)
    raise AssertionError("waited too long")


def col(page, key):
    return [c.key for c in page.model.cols].index(key)


@pytest.fixture
def win(app, tmp_path, monkeypatch):
    from cratedigger.core import config, security
    from cratedigger.ui.main_window import MainWindow
    monkeypatch.setattr(config, "INBOX_DIR", tmp_path / "inbox")
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(security, "signatures_updated_today", lambda: True)
    monkeypatch.setattr(playback, "Engine", FakeEngine)
    monkeypatch.setattr(playback, "duration_of", lambda p: 300.0)
    monkeypatch.setattr(playback, "waveform", lambda p, keep=True: np.ones((2, playback.BARS), np.float32))
    svc = Service(Database(tmp_path / "u.sqlite3"),
                  Settings(library_root=str(tmp_path / "lib"), watch_folders=[], check_updates=False),
                  NicotineBridge(tmp_path / "bridge", tmp_path / "np"))
    pid = svc.db.exec("INSERT INTO playlists(name) VALUES ('Friday')")
    for i in range(40):
        tid = svc.db.exec("INSERT INTO tracks(title, artists, status, genre_folder) VALUES (?,?,?,'House')",
                          (f"Song {i}", f"Artist {i}", "new" if i >= 8 else "review"))
        svc.db.exec("INSERT INTO playlist_tracks VALUES (?,?,?)", (pid, tid, i))
        for u in range(3 if i < 8 else 0):
            svc.db.exec("INSERT INTO candidates(track_id, source, username, path, size, ext, score, quality_tier, flags) "
                        "VALUES (?,'soulseek',?,?,?,'flac',?,1,'[]')", (tid, f"u{u}", f"@@u\\s{i}.flac", 100 + u, 99 - u))
    w = MainWindow(svc)
    w.timer.stop()
    w.inbox_timer.stop()
    w.show()
    app.processEvents()
    yield w
    w.close()
    w.deleteLater()


def test_actions_use_only_the_rows_on_screen(win, monkeypatch):
    page = win.playlist
    win.goto("playlist")
    page.show_playlist(1)
    page.text.setText("Song 1")   # 1 and 10..19
    asked = []
    monkeypatch.setattr(win.svc, "download_plan", lambda tids: (asked.append(tids), ([], {}))[1])
    monkeypatch.setattr(win.svc, "queue_search", lambda ids, **k: (asked.append(ids), 0)[1])
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a: None)
    page.download_ready()
    page.search_new()
    assert [len(x) for x in asked] == [1, 10]


def test_refresh_keeps_selection_and_sorting(win, app):
    win.open_track(1)
    view = win.review.cview
    view.sortByColumn(0, Qt.AscendingOrder)
    view.selectRow(0)
    before = win.review._cand()["id"]
    win.review.load_candidates()
    assert win.review._cand()["id"] == before
    assert view.horizontalHeader().sortIndicatorSection() == 0


@pytest.fixture
def files(win, app, tmp_path, monkeypatch):
    """Tracks 1 to 4 are downloaded: 1 and 2 pass the check, 3 has warnings, 4 is infected."""
    from cratedigger.core import security, service
    from cratedigger.core.security import ScanResult
    monkeypatch.setattr(service, "scan_ahead", lambda paths: None)      # the real scanner takes seconds, where there is one
    clean = ScanResult("clean", [], [], "test")
    monkeypatch.setattr(security, "scan_file", lambda p, **k: clean)
    svc = win.svc
    svc.downloads_to_analyze = lambda: []
    for i, (verdict, av) in enumerate((("ok", "clean"), ("ok", "clean"), ("warn", "clean"), ("bad", "infected")), 1):
        f = tmp_path / f"s{i}.flac"
        f.write_bytes(b"x" * i)
        cid = 3 * i - 2
        svc.db.exec("UPDATE candidates SET state='downloaded', local_path=? WHERE id=?", (str(f), cid))
        svc.db.exec("UPDATE tracks SET status='downloaded', duration_ms=300000 WHERE id=?", (i,))
        svc.db.exec("INSERT INTO local_files(track_id, candidate_id, path, sha1, verdict, av_status, flags, duration_s, "
                    "tag_artist, tag_title) VALUES (?,?,?,?,?,?,'[]',300,?,?)",
                    (i, cid, str(f), str(i), verdict, av, f"Artist {i - 1}", f"Song {i - 1}"))
    win.goto("review")

    def wait():
        for _ in range(500):
            if not win.review._running and not win.review._jobs:
                break
            app.processEvents()
            QtCore.QThread.msleep(5)
        else:
            raise AssertionError("approval did not finish")
    return wait


def _press(win, key):
    win.activateWindow()
    win.review.tview.setFocus()
    QtTest.QTest.keyClick(win.review.tview, key)


def test_review_approve_reject_undo(win, files, app):
    page, svc = win.review, win.svc
    assert page.tproxy.rowCount() == 4 and page.track_id == 1
    page.approve()
    assert page.track_id == 2  # already on the next one while the first is being copied
    files()
    assert svc.db.scalar("SELECT status FROM tracks WHERE id=1") == "in_library"
    page.tview.selectRow(1)
    assert page.track_id == 3
    page.approve()             # by hand: warnings don't stop it
    files()
    assert "with warnings" in page.result.text() and svc.db.scalar("SELECT COUNT(*) FROM library") == 2
    copy = svc.db.scalar("SELECT library_path FROM library WHERE track_id=3")
    page.undo()
    assert not os.path.exists(copy) and svc.db.scalar("SELECT status FROM tracks WHERE id=3") == "downloaded"
    page.show_track(2)
    page.reject()
    assert svc.db.scalar("SELECT state FROM candidates WHERE id=4") == "rejected"
    page.undo()
    assert svc.db.scalar("SELECT state FROM candidates WHERE id=4") == "downloaded"
    assert page.tproxy.rowCount() == 3 and page.b_undo.isHidden() is False  # the first approval can still be undone


def test_review_approve_all_and_infected(win, files):
    page, svc = win.review, win.svc
    page.approve_all()
    files()
    assert svc.db.scalar("SELECT COUNT(*) FROM library") == 2 and page.tproxy.rowCount() == 2
    assert "2 added" in page.result.text() and "2 not added" in page.result.text()
    page.tview.selectAll()
    assert page.b_approve.text() == "Approve 2 files"
    page.approve()
    files()
    assert svc.db.scalar("SELECT COUNT(*) FROM library") == 3  # the infected one never goes in
    assert "infected" in page.result.text()


def test_review_approve_every(win, files, monkeypatch):
    """One button for the whole list, warnings included, with one virus scan for all of it."""
    from cratedigger.core import service
    page, svc = win.review, win.svc
    batches = []
    monkeypatch.setattr(service, "scan_ahead", batches.append)
    assert page.b_every.text() == "Approve all 3" and page.blocked.text() == "1 can't be added"
    page.b_every.click()
    files()
    assert svc.db.scalar("SELECT COUNT(*) FROM library") == 3
    assert len(batches) == 1 and len(batches[0]) == 3
    page.undo()
    assert svc.db.scalar("SELECT COUNT(*) FROM library") == 0 and page.tproxy.rowCount() == 4


def test_review_listening_goes_on(win, files, app, monkeypatch):
    page, p = win.review, win.player
    log = p.engine.log
    _press(win, Qt.Key_Space)
    until(app, lambda: log)
    assert log == [("s1.flac", 100)] and page.b_play.text() == "Pause"   # a third into the song
    _press(win, Qt.Key_Right)
    assert log[-1] == ("seek", 130)
    _press(win, Qt.Key_A)                      # approve: the next song starts
    assert log[-1] == ("s2.flac", 100)
    _press(win, Qt.Key_R)
    assert log[-1] == ("s3.flac", 100)
    win.goto("library")                        # leaving the page does not stop it
    assert p.engine.playing
    win.goto("review")
    _press(win, Qt.Key_Space)                  # pause, and approving now stays silent
    assert not p.engine.playing and page.b_play.text() == "Play"
    n = len(log)
    _press(win, Qt.Key_A)
    files()
    assert len(log) == n
    _press(win, Qt.Key_Space)                  # the infected one is never played
    assert len(log) == n and p.problem and "virus" in p.message


def test_next_in_the_player_moves_the_review_list(win, files, app):
    page, p = win.review, win.player
    _press(win, Qt.Key_Space)
    until(app, lambda: p.engine.log)
    win.player_bar.b_next.click()
    assert p.engine.log[-1] == ("s2.flac", 100) and page.track_id == 2
    page.tview.selectRow(0)                    # looking at another song does not jump back
    p.play_pause()
    assert page.track_id == 1


def test_play_from_a_list(win, app, tmp_path, monkeypatch):
    """The play column: the file if there is one, else the official preview, and only one thing at a time."""
    page, p, svc = win.playlist, win.player, win.svc
    win.goto("playlist")
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"x")
    asked = []
    monkeypatch.setattr(previews, "find", lambda t: (asked.append(t["title"]),
                        previews.Preview("u", "Deezer", "", "") if t["title"] != "Song 2" else None)[1])
    monkeypatch.setattr(previews, "download", lambda *a: clip)
    mine = tmp_path / "mine.flac"
    mine.write_bytes(b"x")
    svc.db.exec("INSERT INTO library(track_id, library_path, artist, title) VALUES (1,?,'A','B')", (str(mine),))

    def click(row):
        page.view.clicked.emit(page.proxy.index(row, 0))
    click(0)
    until(app, lambda: p.source)
    assert p.engine.log == [("mine.flac", 0)] and not asked and "Your file" in win.player_bar.kind.full_text()
    win.player_bar.b_other.click()             # compare with the official one
    until(app, lambda: p.source == "preview")
    assert "30-second preview from Deezer" in win.player_bar.kind.full_text()
    win.player_bar.b_other.click()
    assert p.source == "file"
    win.player_bar.b_next.click()
    until(app, lambda: p.source == "preview")
    assert p.song["title"] == "Song 1" and win.player_bar.title.full_text() == "Song 1"
    click(1)
    assert not p.engine.playing
    click(1)
    assert p.engine.playing and asked == ["Song 0", "Song 1"]
    click(2)
    until(app, lambda: p.problem)
    assert "No official preview" in p.message and win.player_bar.b_other.text() == "Look it up online"
    svc.settings.online_previews = False
    click(3)
    assert "switched off" in p.message and "Song 3" not in asked


def test_space_plays_but_not_while_typing(win, app):
    page = win.playlist
    win.goto("playlist")
    win.activateWindow()
    page.text.setFocus()
    QtTest.QTest.keyClicks(page.text, "Song 1")
    assert page.text.text() == "Song 1" and win.player.song is None
    page.view.selectRow(0)
    page.view.setFocus()
    QtTest.QTest.keyClick(page.view, Qt.Key_Space)
    assert win.player.song["title"] == "Song 1"


def test_review_keys(win, files, app):
    _press(win, Qt.Key_R)
    assert win.svc.db.scalar("SELECT state FROM candidates WHERE id=1") == "rejected"
    _press(win, Qt.Key_A)
    files()
    assert win.svc.db.scalar("SELECT status FROM tracks WHERE id=2") == "in_library"


def test_review_updates_while_open(win, files):
    win.review.tview.selectRow(1)
    win.svc.db.exec("UPDATE candidates SET state='new', local_path=NULL WHERE id=1")
    win.svc.db.exec("UPDATE tracks SET status='review' WHERE id=1")
    win._mark_dirty()
    win.tick()
    win.tick()
    assert win.review.tproxy.rowCount() == 3 and win.review.track_id == 2
    assert "(3)" in win.nav.item(1).text()


def test_blank_library_folder_is_refused(win, monkeypatch):
    said = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical", lambda *a: said.append(a[1]))
    before = win.svc.settings.library_root
    win.settings_page.library_root.setText("  ")
    win.settings_page.save()
    assert said and win.svc.settings.library_root == before


def test_downloads_page(win, monkeypatch):
    from cratedigger.core.service import AUTH_BASES
    svc = win.svc
    for cid in (1, 4):
        svc.authorize(cid, AUTH_BASES[2])
        svc.request_download(cid, refresh_av=False)
    win.goto("downloads")
    page = win.downloads
    assert page.proxy.rowCount() == 2 and not page.notice.isHidden()  # Nicotine+ is not running here
    page.view.selectRow(0)
    assert page.b_cancel.isEnabled() and not page.b_again.isEnabled()
    page.b_cancel.click()
    assert page.count.text().startswith("1 running · 1 stopped")
    win._show_counts()
    assert "(1)" in win.nav.item(0).text() and "1 download stopped" in win.dl_lbl.text()


def test_library_edits_and_rekordbox(win, files, app, tmp_path, monkeypatch):
    from cratedigger.core import rekordbox
    page, svc = win.library, win.svc
    win.review.approve_all()
    files()
    win.goto("library")
    asked = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question",
                        lambda *a: (asked.append(a[1]), QtWidgets.QMessageBox.Yes)[1])
    path = lambda: svc.db.scalar("SELECT library_path FROM library WHERE track_id=1")  # noqa: E731
    monkeypatch.setattr("cratedigger.core.library.write_tags", lambda *a: None)

    def edit(c, value):
        page.proxy.setData(page.proxy.index([r["track_id"] for r in library_view_rows(page)].index(1), c), value)
        app.processEvents()
        app.processEvents()
    edit(col(page, "title"), "Fixed")
    assert Path(path()).parts[-3::2] == ("Friday", "Artist 0 - Fixed.flac") and not asked
    old = tmp_path / "lib" / "House" / "Artist 0 - Fixed.flac"  # as filed by 0.5.1
    old.parent.mkdir()
    Path(path()).rename(old)
    svc.db.exec("UPDATE library SET library_path=? WHERE track_id=1", (str(old),))
    page.refresh()
    assert not page.sort.isHidden()
    edit(col(page, "genre_folder"), "Afro")
    assert path().endswith("Afro/Artist 0 - Fixed.flac") and asked == ["New genre"]
    svc.export_rekordbox()
    edit(col(page, "genre_folder"), "House")
    assert asked == ["New genre", "Rekordbox uses these files"] and "House" in path()
    for _ in range(5):
        win.tick()
    QtCore.QThreadPool.globalInstance().waitForDone(5000)
    app.processEvents()
    assert "House" in open(rekordbox.xml_path(svc.settings)).read() and not svc.export_is_stale()


def library_view_rows(page):
    from cratedigger.ui.common import visible_rows
    return visible_rows(page.proxy)


def test_main_button_follows_the_work(win, monkeypatch):
    page, svc = win.playlist, win.svc
    win.goto("playlist")
    page.show_playlist(1)
    seen = []

    def now(sql=None):
        if sql:
            svc.db.exec(sql)
            page.refresh()
        seen.append(page.main.text())
    now()
    now("UPDATE tracks SET status='searching' WHERE status='new'")
    now("UPDATE tracks SET status='missing' WHERE status='searching'")
    now("UPDATE tracks SET status='downloaded' WHERE status='review'")
    now("UPDATE tracks SET status='in_library' WHERE status='downloaded'")
    page.show_needs_you()
    now()
    page.clear_filter()
    now("UPDATE tracks SET status='in_library'")
    assert seen == ["Find 32 new songs", "Searching, 32 to go…", "Download 8…", "Review 8", "Send to rekordbox…",
                    "Search again for 32", "Send to rekordbox…"]
    svc.db.exec("UPDATE tracks SET status='new'")
    page.refresh()
    assert page.main.text() == "Find these songs" and "40 not searched" in page.steps["find"].state.full_text()
    win.goto("review:choose")
    assert win.stack.currentWidget() is win.review and win.review._scope == "choose"


def test_failed_download_is_visible(win):
    page = win.playlist
    win.svc.db.exec("UPDATE candidates SET state='abandoned', dl_status='File not shared.', dl_failed_at=1 WHERE id=1")
    page.refresh()
    from cratedigger.ui.playlist import plain_status
    assert plain_status(page.model.rows[0]) == "Download failed"
    assert page.model.data(page.model.index(0, col(page, "status")), Qt.ToolTipRole) == "This person no longer shares the file"


def test_permission_starts_empty(win):
    from cratedigger.ui.review import BulkAuthorizeDialog
    plan, _ = win.svc.download_plan([1, 2])
    dlg = BulkAuthorizeDialog(win.svc, plan, win)
    dlg.confirm.setChecked(True)
    assert not dlg.basis.currentData() and not dlg.ok.isEnabled()
    dlg.basis.setCurrentIndex(3)
    assert dlg.ok.isEnabled() and dlg.answer()[0]


def test_import_again_updates_the_playlist(win, tmp_path, monkeypatch):
    csv = tmp_path / "Sunday.csv"
    csv.write_text("Track Name,Artist Name(s),Genres\nOne,A,house\n")
    win.playlist.import_files([str(csv)])
    assert (win.playlist.title.full_text(), win.sidebar.lists.currentItem().text()) == ("Sunday", "Sunday")
    assert win.playlist.model.rowCount() == 1
    csv.write_text("Track Name,Artist Name(s),Genres\nOne,A,house\nTwo,B,techno\n")
    said = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda self: 0)
    monkeypatch.setattr(QtWidgets.QMessageBox, "clickedButton", lambda self: self.buttons()[0])
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a: said.append(a[2]))
    win.playlist.import_files([str(csv)])
    assert win.playlist.model.rowCount() == 2 and "1 new songs, 1 you had" in said[0]
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a: QtWidgets.QMessageBox.Yes)
    win.playlist.delete_playlist()
    assert win.svc.playlist_named("Sunday") is None
    assert win.svc.db.scalar("SELECT COUNT(*) FROM tracks") == 40


def test_sort_button_leaves_rekordbox_songs_unless_told(win, files, app, monkeypatch):
    page, svc = win.library, win.svc
    monkeypatch.setattr("cratedigger.core.library.write_tags", lambda *a: None)
    win.review.approve_all()
    files()
    win.goto("library")
    assert page.sort.isHidden()  # new songs are filed by date already
    for r in svc.db.q("SELECT * FROM library"):
        old = Path(svc.settings.library_root) / "House" / Path(r["library_path"]).name
        old.parent.mkdir(exist_ok=True)
        Path(r["library_path"]).rename(old)
        svc.db.exec("UPDATE library SET library_path=? WHERE id=?", (str(old), r["id"]))
    svc.db.exec("UPDATE library SET exported_at=datetime('now') WHERE track_id=1")
    page.refresh()
    in_genre = lambda: [r[0] for r in svc.db.q("SELECT track_id FROM library WHERE library_path LIKE '%/House/%'")]  # noqa
    n = len(in_genre())
    press = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "exec", lambda box: None)
    monkeypatch.setattr(QtWidgets.QMessageBox, "clickedButton",
                        lambda box: next((b for b in box.buttons() if b.text().startswith(press[0])), None))
    for text, left in (("Cancel", n), ("Move the other", 1), ("Move all", 0)):
        press[:] = [text]
        page.sort_by_date()
        assert len(in_genre()) == left
    assert page.sort.isHidden()


def test_settings_rules_and_reload(win, tmp_path, monkeypatch):
    from cratedigger.core import config
    monkeypatch.setattr(config, "SETTINGS_PATH", tmp_path / "s.json")
    said = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a: said.append(a[2]))
    svc, page = win.svc, win.settings_page
    svc.db.exec("UPDATE tracks SET genres='bossa nova', genre_folder='Unsorted' WHERE id=1")
    svc.settings.auto_note = "changed elsewhere"
    win.goto("settings")
    page.refresh()
    assert page.auto_note.text() == "changed elsewhere"
    page.rules._append("Bossa", "bossa nova, mpb")
    page.rules.table.setCurrentCell(page.rules.table.rowCount() - 1, 0)
    page.rules.move_row(-1)
    page.refresh()
    assert not page.unsaved.isHidden()
    page.save()
    assert svc.settings.genre_rules[-2] == ["Bossa", ["bossa nova", "mpb"]] and "1 unsorted" in said[0]
    assert svc.db.scalar("SELECT genre_folder FROM tracks WHERE id=1") == "Bossa"


def test_window_layout_is_remembered(win):
    from cratedigger.ui.main_window import MainWindow
    win.library.view.setColumnWidth(2, 333)
    win._save_layout()
    again = MainWindow(win.svc)
    again.timer.stop()
    again.inbox_timer.stop()
    assert again.library.view.columnWidth(2) == 333
    assert again.library.view.isColumnHidden(col(again.library, "codec"))
    again.close()
    again.deleteLater()


def test_first_run_starts_in_settings(win):
    assert win.stack.currentWidget() is win.settings_page  # the plugin is not installed in this test


def test_virus_update_can_be_skipped(win, app, monkeypatch):
    import threading
    from cratedigger.core import security
    from cratedigger.ui.common import needs_fresh_av
    monkeypatch.setattr(security, "_skip_until", 0.0)
    monkeypatch.setattr(security, "signatures_updated_today", lambda: False)
    hold, ran = threading.Event(), []
    monkeypatch.setattr(security, "update_signatures_if_new_day",
                        lambda: (hold.wait(5), security.UpdateResult(True, True, ""))[1])
    needs_fresh_av(lambda self: ran.append(1))(win)
    app.processEvents()
    win.findChild(QtWidgets.QProgressDialog).canceled.emit()  # the button
    assert ran == [1] and security._skip_until > 0
    hold.set()
    QtCore.QThreadPool.globalInstance().waitForDone(5000)
    app.processEvents()
    assert ran == [1]  # not a second time when the update finishes


def test_download_button_always_leads_somewhere(win):
    page, svc = win.review, win.svc

    def button(state):
        svc.db.exec("UPDATE candidates SET state=? WHERE id=1", (state,))
        win.goto("review")
        page.set_scope("all")
        page.show_track(1)
        page.cview.selectRow([r["id"] for r in page.cmodel.rows].index(1))
        return page.b_dl.text() if page.b_dl.isEnabled() and not page.b_dl.isHidden() else None
    assert button("new") == "Download this copy…"
    assert button("abandoned") == "Download this copy…"
    assert button("downloaded") == "Download again…"  # the file is gone
    assert button("queued_download") == "See in Downloads"
    page.b_dl.click()
    assert win.stack.currentWidget() is win.downloads
    assert [r["track_id"] for r in win.downloads._rows()] == [1]


def test_needs_you_shows_only_stuck_songs(win):
    page = win.playlist
    win.svc.db.exec("UPDATE tracks SET status='missing' WHERE id IN (20, 21)")
    win.goto("playlist")
    page.steps["you"].click()
    assert page.proxy.rowCount() == 2 and page.main.text() == "Search again for 2"
    page.b_clear.click()
    assert page.proxy.rowCount() == 40


@pytest.fixture
def send(win, app, tmp_path, monkeypatch):
    """The send window on a made-up rekordbox: song 1 is there already, 2 is new, 3 was deleted there."""
    from cratedigger.core import rekordbox_direct as rd
    svc, state = win.svc, {"open": False, "sent": [], "answer": None}
    for i in (1, 2, 3):
        f = tmp_path / f"L{i}.mp3"
        f.write_bytes(b"x")
        svc.db.exec("INSERT INTO library(track_id, library_path, artist, title) VALUES (?,?,?,?)", (i, str(f), "A", f"T{i}"))
    snap = rd.Snapshot([rd.Target("7", "friday", "Gigs"), rd.Target("8", "Other", "")],
                       {rd.path_key(tmp_path / "L1.mp3"): "c1"}, {}, {rd.path_key(tmp_path / "L3.mp3")}, {"7": {"c1"}})

    def fake_send(db, requests, **kw):
        state["sent"].append((requests, kw["expected"]))
        if isinstance(state["answer"], Exception):
            answer, state["answer"] = state["answer"], None
            raise answer
        return {"playlists": [{"name": "friday", "added": 1, "already": 1}], "songs": 1, "new_songs": 1,
                "left_out": ["A - T3: deleted"], "notes": [], "backup": "b"}
    for name, fn in {"ready": lambda: True, "prepare": lambda *a: None, "read": lambda *a: snap, "send": fake_send,
                     "last_send": lambda *a: None, "unfinished": lambda *a: None, "is_open": lambda: state["open"],
                     "undo": lambda db, b: state["sent"].append(("undo", b))}.items():
        monkeypatch.setattr(rd, name, fn)
    from cratedigger.ui.send import SendDialog
    d = SendDialog(svc, 1, win)
    until(app, lambda: d.pages.currentIndex() == 1)
    state["dialog"], state["rd"] = d, rd
    yield state
    d.timer.stop()
    d.deleteLater()


def test_send_window(send, app):
    d = send["dialog"]
    row = d.rows[0]
    assert row.target.currentText() == "Gigs / friday"      # the same name, whatever the capitals
    assert "1 to add" in row.info.text() and "1 already there" in row.info.text() and "deleted" in row.info.text()
    assert d.b_send.text() == "Send 1 song"
    row.target.setCurrentIndex(0)                           # a new playlist gets both
    assert d.b_send.text() == "Send 2 songs"
    row.tick.setChecked(False)
    assert not d.b_send.isEnabled()
    row.tick.setChecked(True)
    d.b_send.click()
    until(app, lambda: d.pages.currentIndex() == 3)
    assert send["sent"] == [([(1, None)], [2])] and "1 song sent" in d.head.text() and "T3" in d.text.text()
    d.b_undo.click()
    until(app, lambda: d.head.text() == "Taken back")
    assert send["sent"][-1] == ("undo", "b")


def test_send_waits_for_rekordbox_to_close(send, app):
    d, rd = send["dialog"], send["rd"]
    d.timer.setInterval(10)
    send["open"], send["answer"] = True, rd.RekordboxOpen("Rekordbox is open.")
    d.b_send.click()
    until(app, lambda: d.pages.currentIndex() == 2)
    d._stop_waiting()                                       # Cancel: nothing is sent later
    send["open"] = False
    until(app, lambda: d.pages.currentIndex() == 1)
    for _ in range(10):
        app.processEvents()
        QtCore.QThread.msleep(5)
    assert len(send["sent"]) == 1
    send["open"], send["answer"] = True, rd.RekordboxOpen("Rekordbox is open.")
    d.b_send.click()
    until(app, lambda: d.pages.currentIndex() == 2)
    send["open"] = False
    until(app, lambda: d.pages.currentIndex() == 3)
    assert len(send["sent"]) == 3


def test_send_shows_the_numbers_again_when_they_changed(send, app):
    d, rd = send["dialog"], send["rd"]
    send["answer"] = rd.Changed("Please check the numbers again.")
    d.b_send.click()
    until(app, lambda: d.pages.currentIndex() == 1 and not d.note.isHidden())
    assert "check the numbers" in d.note.text()
    send["answer"] = rd.Unsupported("Unknown version.")
    d.b_send.click()
    until(app, lambda: d.pages.currentIndex() == 3)
    assert not d.b_xml2.isHidden() and d.b_undo.isHidden()


def test_send_keeps_a_chosen_new_playlist(send, app):
    d, rd = send["dialog"], send["rd"]
    d.rows[0].target.setCurrentIndex(0)
    send["open"], send["answer"] = True, rd.RekordboxOpen("Rekordbox is open.")
    d.b_send.click()
    until(app, lambda: d.pages.currentIndex() == 2)
    d._stop_waiting()
    until(app, lambda: d.pages.currentIndex() == 1)
    assert d.rows[0].target.currentIndex() == 0


def test_send_names_the_app_that_is_in_the_way(send, app):
    d, rd = send["dialog"], send["rd"]
    send["answer"] = rd.RekordboxOpen("Another app is still using the rekordbox library: Backup.")
    d.b_send.click()
    until(app, lambda: d.pages.currentIndex() == 3)
    assert "Backup" in d.text.text() and not d.b_again.isHidden() and not d.timer.isActive()
    n = len(send["sent"])
    d.b_again.click()
    until(app, lambda: len(send["sent"]) > n)       # the same send once more


def test_what_is_in_rekordbox_already_counts_as_sent(send, app, win):
    win.svc.db.exec("DELETE FROM library WHERE track_id IN (2,3)")
    win.svc.db.exec("UPDATE tracks SET status='in_library' WHERE id=1")
    d = send["dialog"]
    d.start()
    until(app, lambda: d.pages.currentIndex() == 1)
    assert d.b_send.isEnabled() and d.b_send.text() == "All there already, done"
    d.rows[0].picked = True                         # only looked at another one, then Cancel: nothing is remembered
    d.reject()
    win.playlist.show_playlist(1)
    assert win.playlist.steps["send"].state.text() == "1 to send"
    d.b_send.click()
    win.playlist.show_playlist(1)
    assert win.playlist.steps["send"].state.text() == "All 1 sent"


def test_review_from_a_playlist_stays_in_it(win, files):
    pid = win.svc.db.exec("INSERT INTO playlists(name) VALUES ('Other')")
    win.svc.db.exec("UPDATE playlist_tracks SET playlist_id=? WHERE track_id=2", (pid,))
    win.goto("playlist")
    win.playlist.show_playlist(pid)
    win.playlist.steps["review"].click()
    assert [r["id"] for r in win.review.tmodel.rows] == [2] and "Other" in win.review.only.full_text()
    win.review.b_everywhere.click()
    assert len(win.review.tmodel.rows) == 4
    win.playlist.steps["review"].click()
    win.goto("review")                              # from the side: everything
    assert len(win.review.tmodel.rows) == 4


def test_one_set_up_for_several_plays(win, app, monkeypatch):
    import time
    from cratedigger.ui.player import song
    p, runs = win.player, []
    p._ready = False
    monkeypatch.setattr(p.engine, "prepare", lambda progress=None: (time.sleep(.1), runs.append(1)))
    found = []
    monkeypatch.setattr(p, "_find", lambda *a: found.append(p.song["title"]))
    for t in "abc":
        p.play(song(None, "A", t))
    until(app, lambda: found)
    assert len(runs) == 1 and found == ["c"]


def test_track_rows_agree_with_the_copies(win):
    from cratedigger.ui.playlist import track_rows
    db = win.svc.db
    db.exec("DELETE FROM candidates")
    for tid, state, score, flags in ((1, "new", 90, "[]"), (1, "rejected", 99, "[]"), (2, "new", 90, '["private file"]'),
                                     (3, "selected", 60, "[]"), (4, "abandoned", 90, "[]")):
        db.exec("INSERT INTO candidates(track_id,source,username,path,ext,score,quality_tier,flags,state,dl_status) VALUES "
                "(?,'soulseek','u',?,'mp3',?,2,?,?,'Gone')", (tid, state, score, flags, state))
    for pid in (None, 1):
        r = {r["id"]: r for r in track_rows(db, 70, pid)}
        assert [r[i]["ready"] for i in range(1, 6)] == [1, 0, 1, 0, 0]
        assert [r[i]["best_score"] for i in range(1, 6)] == [90, 90, 60, 90, None]
        assert [r[i]["n_results"] for i in range(1, 6)] == [2, 1, 1, 1, 0]
        assert r[4]["dl_error"] == "Gone" and r[1]["dl_error"] is None


def test_lists_need_no_sideways_scrolling(win, files, app):
    win.show()
    for size in ((1060, 640), (1360, 860)):
        win.resize(*size)
        for page, view in ((win.playlist, win.playlist.view), (win.review, win.review.tview)):
            if page is win.review and size[0] == 1060:
                continue                            # there the artist, also on the card, is off the edge
            win.goto("playlist" if page is win.playlist else "review")
            for _ in range(20):
                app.processEvents()
                QtCore.QThread.msleep(5)
            assert view.horizontalScrollBar().maximum() == 0


def test_library_that_cannot_be_put_back_can_be_left(send, app, monkeypatch):
    d, rd, left = send["dialog"], send["rd"], []

    def recover(*a):
        raise rd.Unsupported("unknown version")
    monkeypatch.setattr(rd, "unfinished", lambda *a: None if left else "backup")
    monkeypatch.setattr(rd, "recover", recover)
    monkeypatch.setattr(rd, "keep", left.append)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *a: QtWidgets.QMessageBox.Yes)
    d.start()
    assert not d.b_fix.isHidden() and d.b_leave.isHidden()
    d.b_fix.click()
    until(app, lambda: not d.b_leave.isHidden())
    d.b_leave.click()
    until(app, lambda: d.pages.currentIndex() == 1)
    assert left == ["backup"]
